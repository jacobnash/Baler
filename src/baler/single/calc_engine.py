"""Calculations step 2: the engine (todo/calculations-design.md, revision 2).

Each tick (every minute, and on demand) every enabled calc, in dependency order, brings each target's output
up to date:
- from its watermark (the end of what it has computed), less one interval for a bucket not yet complete;
- and from the earliest late write to any of its inputs since it last looked (history.dirty_log: a pull or
  import catching up, a backfill, an edit, a delete), so late data reaches the outputs;
- recomputing a span replaces the output's samples in it (history.replace_point_range), so samples a new run
  doesn't produce don't stay behind.

The expression runs in the console worker (the same sandbox and pandas as rules and the console), a month of
input at a time. Output points are ordinary records (`point his computed calcId`), linked to their target,
in the target's site zone. Five failures in a row switch a calc off, with the error kept.

Units are carried through the expression (infer_unit): a difference of two temperatures is a temperature
difference (Δ°F), a temperature plus a difference is a temperature, two temperatures can't be added. A unit
the calc declares that disagrees with what its expression gives is refused for that target.
"""

from __future__ import annotations

import ast
import heapq
import itertools
import json
import math
import os
import threading
import time
from datetime import datetime, timedelta, timezone

from baler import hisquery as _hq  # record ids into filters: _hq.ref
from baler.single import (
    calc_due,
    calc_failed,
    calc_params,
    calc_quality,
    calc_unchecked,
    calcs,
    units,
)

DAY_MS = 86_400_000
PIECE_MS = 92 * DAY_MS          # a quarter of input per job: a worker call takes several (BATCH_SAMPLES)
SERIES_PAD_MS = 6 * 3600_000     # input read before a span, for rolling windows and the first bucket's fill
MAX_FAILURES = 5


# ------------------------------------------------------------------ units through the expression

# A value in the expression is a unit (str), a plain number ("1") or unknown (None). A unit is weak ("~kW")
# once scaled by a plain number: kW * 0.25 may well be kWh, so a declared unit overrides it. A sum of n
# temperatures ("2×°F") means nothing until divided by a number: (rat + mat) / 2 is a temperature.

_SAME = {"mean", "max", "min", "median", "rolling", "resample", "shift", "clip", "where", "mask", "fillna", "ffill",
         "bfill", "abs", "round", "interpolate", "first", "last", "ewm", "quantile", "asfreq", "copy", "astype"}


def _split(u: str) -> tuple[str, bool, int]:
    weak = u.startswith("~")
    u = u.lstrip("~")
    n, _, base = u.rpartition("×")
    return base, weak, int(n) if n else 1


_TEMP = ("temperature", "temperature differential")
_ABSOLUTE = {"Δ°F": "°F", "Δ°C": "°C", "ΔK": "K"}


def _temps(u: str, n: int) -> tuple[str, int]:
    """(the absolute unit, how many temperatures): a temperature counts 1, a difference 0."""
    return (u, n) if units.dimension(u) == "temperature" else (_ABSOLUTE.get(units.name(u), u), 0)


def _plus(a, b, minus: bool, where: str):
    if a == "1":
        return b
    if b == "1":
        return a
    if a is None or b is None:
        return None
    (ua, wa, na), (ub, wb, nb) = _split(a), _split(b)
    weak = "~" if wa or wb else ""
    da, db = units.dimension(ua), units.dimension(ub)
    if da in _TEMP and db in _TEMP:  # a + (b - c) is a temperature; a + b only once divided: (a + b) / 2
        (base, ka), (_, kb) = _temps(ua, na), _temps(ub, nb)
        k = ka - kb if minus else ka + kb
        return weak + (base if k == 1 else units.difference(base) if k == 0 else f"{k}×{base}")
    if da != db:
        if weak:
            return None
        raise calcs.CalcError(f"{where}: {ua} {'-' if minus else '+'} {ub}: different kinds of quantity")
    return weak + ua


def infer(expr: str, known: dict[str, str | None]) -> tuple[str | None, bool]:
    """(unit, sure): the unit `expr` gives when its names have the units in `known` (None: no unit known),
    None when it can't tell (a product or ratio of two units, a function it doesn't know); sure is False
    when a plain number scaled it. CalcError for a sum that means nothing."""
    tree = ast.parse(expr, "<calc>", "exec")
    env = dict(known)

    def u(node):
        if isinstance(node, ast.Constant) and isinstance(node.value, (int, float)) and not isinstance(node.value, bool):
            return "1"
        if isinstance(node, ast.Name):
            return env.get(node.id)
        if isinstance(node, ast.UnaryOp):
            return u(node.operand)
        if isinstance(node, ast.BinOp):
            a, b = u(node.left), u(node.right)
            if isinstance(node.op, (ast.Add, ast.Sub)):
                return _plus(a, b, isinstance(node.op, ast.Sub), ast.unparse(node))
            if isinstance(node.op, (ast.Mult, ast.Div)) and "1" in (a, b):
                x = b if a == "1" else a
                if x in (None, "1"):
                    return x
                base, weak, n = _split(x)
                if n != 1:  # a sum of temperatures over a number: their mean (or a weighted one)
                    return ("~" if weak else "") + base if n > 1 and isinstance(node.op, ast.Div) else None
                return "~" + base
            return None
        if isinstance(node, ast.Call):
            f = node.func
            if isinstance(f, ast.Attribute) and f.attr == "diff":
                x = u(f.value)
                if x in (None, "1"):
                    return x
                base, weak, n = _split(x)
                return None if n != 1 else ("~" if weak else "") + units.difference(base)
            if isinstance(f, ast.Attribute) and f.attr in _SAME:
                return u(f.value)
            if isinstance(f, ast.Name) and f.id == "abs" and node.args:
                return u(node.args[0])
            return None
        if isinstance(node, ast.Attribute):
            return u(node.value) if node.attr in _SAME else None
        if isinstance(node, ast.Subscript):
            return u(node.value)
        return None

    last = None
    for st in tree.body:
        if isinstance(st, ast.Assign) and len(st.targets) == 1 and isinstance(st.targets[0], ast.Name):
            env[st.targets[0].id] = last = u(st.value)
        elif isinstance(st, ast.Expr):
            last = u(st.value)
    if any(isinstance(st, ast.Assign) for st in tree.body):
        last = env.get("result")
    if last in (None, "1"):
        return None, True
    base, weak, n = _split(last)
    if n < 0:
        raise calcs.CalcError(f"{expr.strip()}: a temperature difference minus a temperature ({base}) means nothing")
    if n > 1:
        raise calcs.CalcError(f"{expr.strip()}: adding temperatures ({base}) means nothing; a difference does, "
                              "and a mean divides their sum: (a + b) / 2")
    return base, not weak


def infer_unit(expr: str, known: dict[str, str | None]) -> str | None:
    """The unit `expr` gives (infer), sure or not."""
    return infer(expr, known)[0]


def output_unit(d: dict, row: dict) -> tuple[str | None, str | None]:
    """(unit, problem): the output's unit for one bound target, from the inputs' units through the
    expression, checked against the unit the calc declares."""
    known = {n: (b.get("convert", {}).get("to") or b.get("unit")) for n, b in row["inputs"].items()}
    known.update({n: p.get("unit") for n, p in d["params"].items()})
    try:
        got, sure = infer(d["expr"], known)
    except calcs.CalcError as exc:
        return None, str(exc)
    want = d.get("unit")
    if want and got and sure and not units.compatible(want, got):
        what = f"{got} ({units.dimension(got)})"
        return None, f"the expression gives {what}; the calc says {want} ({units.dimension(want)})"
    return want or got, None


# ------------------------------------------------------------------ reach: how far after an input change the output can differ

CALENDAR = {"day": 1, "week": 7, "month": 31, "quarter": 92, "year": 366}  # longest, in days, for comparing
_CAL_RULES = {"D": "day", "W": "week", "M": "month", "ME": "month", "MS": "month", "BM": "month", "BMS": "month",
              "Q": "quarter", "QE": "quarter", "QS": "quarter", "Y": "year", "YE": "year", "YS": "year",
              "A": "year", "AS": "year"}
_PERIODS = {"D": "day", "W": "week", "M": "month", "Q": "quarter", "Y": "year", "A": "year"}
_ELEMENTWISE = {"abs", "round", "clip", "where", "mask", "astype", "isna", "notna", "isnull", "notnull", "between",
                "replace", "copy", "eq", "ne", "lt", "le", "gt", "ge", "add", "sub", "mul", "div", "truediv", "pow",
                "floordiv", "mod", "radd", "rsub", "rmul", "rdiv", "maximum", "minimum", "fmax", "fmin", "sqrt", "log",
                "log10", "exp", "sign", "floor", "ceil", "isnan", "isfinite", "float", "int", "bool", "min", "max",
                "logical_and", "logical_or", "logical_not", "square", "power", "hypot", "dropna",
                # index operations, one label each: the index as a series, and a series back as an index
                # (meter_kwh labels each rise at the reading before: pd.DatetimeIndex(e.index.to_series().shift(1)),
                # its shift a lag like any other)
                "to_series", "DatetimeIndex"}
_AGG = {"mean", "sum", "max", "min", "median", "std", "var", "count", "first", "last", "quantile", "apply", "agg",
        "aggregate", "prod", "size", "nunique", "any", "all", "ohlc", "sem"}
_CUMULATIVE = {"cumsum", "cumprod", "cummax", "cummin", "cumcount", "expanding"}
_FILLS = {"ffill", "pad", "interpolate"}            # forward without a limit: carried to the next reading, however far
_WHOLE = {"bfill", "backfill", "sort_values", "sort_index", "rank", "argsort", "nlargest", "nsmallest",
          "drop_duplicates", "duplicated", "unique", "value_counts", "describe"}  # depend on the series either side
_LAG = {"shift", "diff", "pct_change"}


def _rule(text: str, calendar: bool):
    """A pandas window (a duration) or, for resample, a frequency that may be a calendar period: ("ms", n) or
    ("cal", period), or None if it isn't one."""
    import pandas as pd

    t = text.strip()
    num = "".join(ch for ch in t[:len(t) - len(t.lstrip("0123456789"))])
    unit = t[len(num):].upper()
    if calendar and unit in _CAL_RULES and num in ("", "1"):
        return ("cal", _CAL_RULES[unit])
    if unit in _CAL_RULES and unit not in ("D", "W"):
        return None  # months and years have no fixed length
    try:
        return ("ms", int(pd.to_timedelta(t if unit != "W" else f"{int(num or 1) * 7}D").total_seconds() * 1000))
    except (ValueError, TypeError):
        return None


def derive_reach(expr: str, interval: str | None = None) -> dict:
    """How far after an input change this expression's output can differ, worked out from it:
    - "ms": the longest window or lag; "cal": a calendar period a fold or grouping covers;
    - "unbounded": the change carries forward to the end (a running total, a forward fill, ewm);
    - "whole": an output may depend on the whole history, before the change too (a whole-series mean or max, a
      sort or rank, a backward fill, or a call it doesn't know: can't be analysed, so assumed);
    - "why": what set it; "uncertain": the parts an author may know better (a fill that never meets a gap, an
      unknown call), where a declared reach is accepted on the author's word and checked (check_target).
    CalcError if it looks ahead (shift(-n))."""
    import ast as _ast

    bucket = calcs.INTERVALS[interval] * 1000 if interval else 0
    out = {"ms": 0, "cal": None, "unbounded": False, "whole": False, "why": [], "uncertain": [], "certain_unbounded": False,
           "bins": []}
    groupbys = []
    grouped = []  # calendar periods the expression groups by (to_period("M")): a running total restarts there
    cumulative = []

    def ms(n: int, why: str):
        out["ms"] = max(out["ms"], n)
        out["why"].append(why)

    def cal(period: str, why: str):
        if out["cal"] is None or CALENDAR[period] > CALENDAR[out["cal"]]:
            out["cal"] = period
        out["why"].append(why)

    def forward(why: str):
        out["unbounded"] = True
        out["why"].append(why)
        out["uncertain"].append(why)

    def whole(why: str):
        out["whole"] = True
        out["why"].append(why)
        out["uncertain"].append(why)

    def window(arg, name: str, src: str):
        if isinstance(arg, _ast.UnaryOp) and isinstance(arg.op, _ast.USub) and isinstance(arg.operand, _ast.Constant):
            arg = _ast.Constant(-arg.operand.value) if isinstance(arg.operand.value, (int, float)) else arg
        if isinstance(arg, _ast.Constant) and isinstance(arg.value, str):
            got = _rule(arg.value, calendar=name == "resample")
            if got and got[0] == "ms":
                ms(got[1], src)
            elif got:
                cal(got[1], src)
            else:
                whole(f"{src}: a window it can't read")
        elif isinstance(arg, _ast.Constant) and isinstance(arg.value, int) and not isinstance(arg.value, bool):
            if arg.value < 0:
                raise calcs.CalcError(f"{src}: a calc can't look ahead: it would change outputs before a late reading")
            if bucket:
                ms(arg.value * bucket, src)
            else:  # n readings back, at whatever spacing the inputs have: as far back as the data is sparse
                forward(f"{src}: {arg.value} readings back, with no interval")
        else:
            whole(f"{src}: a window it can't read")

    tree = _ast.parse(expr, "<calc>", "exec")
    for node in _ast.walk(tree):
        if not isinstance(node, _ast.Call):
            continue
        f = node.func
        name = f.attr if isinstance(f, _ast.Attribute) else f.id if isinstance(f, _ast.Name) else None
        src = _ast.unparse(node)[:80]
        kw = {k.arg: k.value for k in node.keywords}
        first = node.args[0] if node.args else None
        if name == "rolling":
            window(first if first is not None else kw.get("window"), name, src)
        elif name in _LAG:
            n = first if first is not None else kw.get("periods")
            window(n if n is not None else _ast.Constant(1), name, src)
        elif name == "resample":
            rule = first if first is not None else kw.get("rule")
            window(rule, name, src)
            if not bucket:  # no interval: its outputs are stamped at each bin's start, before a change in it
                text = rule.value if isinstance(rule, _ast.Constant) and isinstance(rule.value, str) else None
                got = _rule(text, calendar=True) if text else None
                const = {k: v.value for k, v in kw.items() if isinstance(v, _ast.Constant)}
                moved = [k for k in ("offset", "origin", "base", "loffset") if k in kw] + [
                    k for k in ("closed", "label") if k in kw and k not in const]
                if moved:  # bins moved off the local day's grid, or edges it can't read
                    whole(f"{src}: bins moved by {', '.join(moved)}, with no interval")
                elif got and got[0] == "cal":
                    # a bin anchored at its period's end (W, M, Q, Y: closed on the right), or labelled at its
                    # left edge, holds the last day of the period before: from that day (_snap)
                    unit = text.strip().lstrip("0123456789").upper()
                    early = unit not in ("D", "MS", "BMS", "QS", "YS", "AS") or const.get("label") == "left" \
                        or const.get("closed") == "right"
                    out["bins"].append(("cal", got[1], early))
                elif got and 3_600_000 % got[1] == 0:  # divides an hour: the same grid every day, clock change or
                    out["bins"].append(got)  # not (pandas starts the bins at the first day read's midnight)
                else:  # bins it can't line up with a period: only a recompute of everything is right
                    whole(f"{src}: bins it can't line up with a calendar period or an hour, with no interval")
        elif name == "rise_days":  # each rise pairs a reading with the one before, booked by local day
            window(_ast.Constant(1), name, src)
            cal("day", src)
        elif name == "to_period":
            arg = first if first is not None else kw.get("freq")
            if isinstance(arg, _ast.Constant) and isinstance(arg.value, str) and arg.value.upper()[:1] in _PERIODS:
                grouped.append(_PERIODS[arg.value.upper()[:1]])
                if not bucket:
                    out["bins"].append(("cal", _PERIODS[arg.value.upper()[:1]], False))
            else:
                whole(f"{src}: a period it can't read")
        elif name in _CUMULATIVE:
            cumulative.append(src)
        elif name in _FILLS or (name == "fillna" and "method" in kw):
            lim = kw.get("limit")
            back = name == "fillna" and isinstance(kw["method"], _ast.Constant) and str(kw["method"].value) in ("bfill", "backfill")
            if back:
                whole(f"{src}: fills backward")
            elif isinstance(lim, _ast.Constant) and isinstance(lim.value, int) and bucket:
                ms(lim.value * bucket, src)
            else:
                forward(f"{src}: carries a value forward to the next reading, however far")
        elif name == "ewm":
            forward(f"{src}: every earlier reading keeps some weight")
        elif name in _WHOLE:
            whole(f"{src}: depends on the series either side")
        elif name in ("groupby", "fillna"):
            if name == "groupby":  # a group is looked at by its key (to_period); fillna(value) is pointwise
                groupbys.append(src)
        elif name in _AGG:  # on a window, a resample or a group: inside their reach; on the whole series: not
            recv = f.value if isinstance(f, _ast.Attribute) else None
            on = recv.func.attr if isinstance(recv, _ast.Call) and isinstance(recv.func, _ast.Attribute) else None
            ax = kw.get("axis")  # across the columns (axis=1): one row's points, pointwise
            across = isinstance(ax, _ast.Constant) and ax.value in (1, "columns")
            if on not in ("rolling", "resample", "groupby", "expanding", "ewm") and not across:
                whole(f"{src}: over the whole series")
        elif name in _ELEMENTWISE:
            pass
        else:
            whole(f"{src}: not a call it knows, so it can't be analysed")
    if groupbys and not bucket and not grouped:  # grouped by a key it can't read, with no interval: the group's
        whole(f"{groupbys[0]}: grouped by a key it can't read, with no interval")  # stamp may be before a change
    if cumulative and grouped:  # a running total within each calendar period: it restarts at the next
        for g in grouped:
            cal(g, f"running total by {g}")
    elif cumulative:
        out["unbounded"] = out["certain_unbounded"] = True
        out["why"].extend(cumulative)
    elif grouped:
        for g in grouped:
            cal(g, f"grouped by {g}")
    return out


def _parse_reach(v) -> dict | None:
    if v in (None, ""):
        return None
    if v == "unbounded":
        return {"ms": 0, "cal": None, "unbounded": True, "whole": False}
    if isinstance(v, str) and v in CALENDAR:
        return {"ms": 0, "cal": v, "unbounded": False, "whole": False}
    return {"ms": int(float(v) * 1000), "cal": None, "unbounded": False, "whole": False}


def reach_of(d: dict) -> dict:
    """The reach the engine uses: the calc's declared one (`reach`: seconds, day/week/month/quarter/year, or
    unbounded) if it has one, else what derive_reach finds; `says`, the sentence the editor and Explain show;
    `on_trust` when a declared reach narrows what couldn't be analysed (checked by check_target)."""
    if d["shape"] == "periods":  # a rule's reach is its lookback, declared with it
        from baler.single import calc_periods

        ms = int(d.get("lookback_min") or 60) * 60_000
        none = {"ms": ms, "cal": None, "unbounded": False, "whole": False, "why": [], "uncertain": [],
                "certain_unbounded": False, "bins": []}
        return {**none, "declared": True, "derived": none, "on_trust": False, "says": calc_periods.says(d)}
    got = derive_reach(d["expr"], d.get("interval"))
    if any("energy" in s for s in d["inputs"].values()) and not got["cal"]:  # a reading changes its whole day's kWh
        got = {**got, "cal": "day", "why": [*got["why"], "energy: kWh per whole day"]}
    declared = _parse_reach(d.get("reach"))
    eff = dict(declared) if declared else {k: got[k] for k in ("ms", "cal", "unbounded", "whole")}
    eff.update(declared=bool(declared), derived=got, bins=got["bins"],
               on_trust=bool(declared) and bool(got["uncertain"]) and not declared["unbounded"])
    eff["says"] = _says(eff, not d.get("interval"))
    return eff


def _dur(ms: int) -> str:
    for n, word in ((DAY_MS, "day"), (3_600_000, "hour"), (60_000, "minute"), (1000, "second")):
        if ms >= n and ms % n == 0:
            k = ms // n
            return f"{k} {word}{'s' if k != 1 else ''}"
    return f"{ms / 1000:g} seconds"


def _says(eff: dict, held: bool) -> str:
    """The editor's sentence: "A late reading recomputes ..."."""
    got = eff["derived"]
    start = ("from its time until that input's next reading (it is held forward till then)" if held
             else "its own bucket")
    if eff.get("whole"):
        what = "the whole history, before and after it, and so does every new reading"
    elif eff["unbounded"]:
        what = "everything after it"
    else:
        more = []
        if eff["ms"]:
            more.append(f"the following {_dur(eff['ms'])}")
        if eff["cal"]:
            more.append(f"the rest of its {eff['cal']} in the site's zone")
        what = start + (", and " + " and ".join(more) if more else "")
    if eff["on_trust"]:
        why = (" (declared. The expression can't be fully analysed: " + "; ".join(got["uncertain"][:2])
               + ". The declaration is taken on trust and checked: a target a night is recomputed in full and "
               "compared)")
    elif eff["declared"]:
        why = " (declared)"
    elif got["uncertain"]:
        why = (": " + "; ".join(got["uncertain"][:2]) + ". If you know it reaches less far, declare reach to narrow "
               "that (it is then checked against a full recompute)")
    elif got["why"]:
        why = " (from " + "; ".join(got["why"][:3]) + ")"
    else:
        why = ""
    return f"A late reading recomputes {what}{why}."


def check_reach(d: dict) -> None:
    """CalcError if a declared reach is shorter than what the expression certainly needs (its windows, its
    calendar folds, a running total). Narrowing what can't be analysed is accepted, on trust (reach_of)."""
    got = derive_reach(d["expr"], d.get("interval"))
    dec = _parse_reach(d.get("reach"))
    if not dec or dec["unbounded"]:
        return
    if got["certain_unbounded"]:
        raise calcs.CalcError("reach: the expression keeps a running total since the start (" + "; ".join(got["why"][:2])
                              + "): its reach is unbounded")
    longest = max(dec["ms"], CALENDAR.get(dec["cal"], 0) * DAY_MS)
    if got["ms"] > longest:
        raise calcs.CalcError(f"reach: the expression looks back {_dur(got['ms'])} ({'; '.join(got['why'][:2])}); "
                              f"a reach of {_dur(longest) if longest else 0} would leave results stale")
    if got["cal"] and (not dec["cal"] or CALENDAR[dec["cal"]] < CALENDAR[got["cal"]]) and longest < CALENDAR[got["cal"]] * DAY_MS:
        raise calcs.CalcError(f"reach: the expression folds by {got['cal']}; declare at least {got['cal']}")


# ------------------------------------------------------------------ the run, in the console worker

_CALC = r"""
import numpy as _np, pandas as _pd


class _CalcFns:
    "the saved functions, defined again with a computed point's own names as their globals"


def _calc_fns():
    # #504 (code_places): fn in a calc, as in the console. Each is defined with np, pd, held and rise_days as its
    # globals; one whose definition itself fails here is left out. This is no confinement: what code in a calc can
    # reach is what its expression could already
    _f = _CalcFns()
    for _n, _src in (globals().get("__fn_sources__") or {}).items():
        _g = {"np": _np, "pd": _pd, "held": held, "rise_days": rise_days, "__builtins__": __builtins__}
        try:
            exec(compile(_src, "<function " + _n + ">", "exec"), _g)
        except Exception:
            continue
        if callable(_g.get(_n)):
            setattr(_f, _n, _g[_n])
    return _f


_FN = _calc_fns()


def _energy_daily(spec, TZ):
    # a site's kWh per whole local day by the Energy page's own program (energy.TEMPLATE), over the job's span;
    # days with readings for only part of the day left out, as energy_daily() and the Energy page do
    _ens = {"pd": _pd, "np": _np, "read_all": read_all, "his_read": his_read, "degree_days": degree_days,
            **spec["vars"]}
    exec(compile(spec["template"], "<energy>", "exec"), _ens)
    rows = _ens["out"]
    if not rows or not rows[0]["daily"]:
        return _pd.Series(dtype=float)
    r = rows[0]
    days = sorted(d for d, v in r["daily"].items() if v is not None and d not in r["partial_days"])
    idx = _pd.DatetimeIndex([_pd.Timestamp(d) for d in days]).tz_localize(
        r.get("tz") or TZ, ambiguous=_np.ones(len(days), dtype=bool), nonexistent="shift_forward")
    return _pd.Series([r["daily"][d] for d in days], index=idx, dtype=float).tz_convert(TZ)


def _series(t, v, scale=None, offset=None, mask=None):
    _s = _mask(_pd.to_numeric(_pd.Series(v, index=_pd.to_datetime(t, unit="ms", utc=True)), errors="coerce"), mask)
    return _s * scale + offset if scale is not None else _s


def _mask(s, spans):
    # a sensor-health period: the input is absent over it (NaN), and a reading before it isn't held into it
    if not spans or not len(s):
        return s
    s = s.sort_index()
    ms = s.index.as_unit("ms").asi8
    m = _np.zeros(len(s), dtype=bool)
    for a, b in spans:
        m |= (ms >= a) & (ms < b)
    s = s.astype(float).copy()
    s[m] = _np.nan
    starts = [a for a, b in spans if a > ms[0] and a not in set(ms.tolist())]
    if starts:
        s = _pd.concat([s, _pd.Series(_np.nan, index=_pd.to_datetime(starts, unit="ms", utc=True))]).sort_index()
    return s


def _cover(s, a, b, usual=None):
    # the share of each [a, b) (ms) the readings of s covered: a reading covers to the next reading (a masked
    # or unreadable one included) or its usual interval (the median gap of the good ones), whichever is sooner
    out = _np.zeros(len(a))
    if not len(s):
        return out
    s = s.sort_index()
    t = s.index.as_unit("ms").asi8
    ok = s.notna().to_numpy()
    if not ok.any():
        return out
    st = t[ok]
    if len(st) >= 50:  # enough readings: each judged by the gaps around it (an input can change its interval)
        g = _np.diff(st).astype(float)
        g = _np.append(g, g[-1])
        usual = _pd.Series(g).rolling(49, center=True, min_periods=1).median().to_numpy()
    elif usual is None:  # a few readings: the usual interval from before them, else theirs
        usual = float(_np.median(_np.diff(st))) if len(st) > 1 else float(_np.max(b - a))
    nxt = _np.append(t[1:], _np.iinfo(_np.int64).max)[ok]
    ln = _np.maximum(_np.minimum(nxt - st, usual), 0).astype(float)
    cum = _np.concatenate([[0.0], _np.cumsum(ln)])

    def upto(x):
        k = _np.searchsorted(st, x, side="right") - 1
        kk = _np.maximum(k, 0)
        return _np.where(k >= 0, cum[kk] + _np.clip(x - st[kk], 0, ln[kk]), 0.0)

    return _np.clip((upto(b) - upto(a)) / _np.maximum(b - a, 1), 0, 1)


def _one(INPUTS, TZ, START, END, FROM, UNTIL=None, P=None, EXPLAIN=None):
    _fr, _raw, _usual, _first = {}, {}, {}, {}
    for _name, _spec in INPUTS.items():
        if _spec.get("kind") == "energy":
            _fr[_name] = _energy_daily(_spec, TZ)
            continue
        if _spec.get("kind") == "all":  # every matching point, as his_read gives them: a column each, as read
            _cols = {k: _series(*c[:4], mask=(_spec.get("masks") or {}).get(k)) for k, c in _spec["cols"].items()}
            _raw[_name] = _cols
            _usual.update({(_name, k): c[4] for k, c in _spec["cols"].items() if len(c) > 4})
            _first.update({k: c[5] for k, c in _spec["cols"].items() if len(c) > 5 and c[5] is not None})
            _df = _pd.DataFrame(_cols) if _cols else _pd.DataFrame()
            if len(_df.index):
                _df.index = _pd.DatetimeIndex(_df.index).tz_convert(TZ)
            _fr[_name] = _df.sort_index()
            continue
        _s = _pd.to_numeric(_pd.Series(_spec["v"], index=_pd.to_datetime(_spec["t"], unit="ms", utc=True)),
                            errors="coerce")
        if _spec.get("prior") is not None and not (len(_s) and _s.index[0] <= _pd.Timestamp(START)):
            _p = _pd.Series([_spec["prior"][1]], index=_pd.to_datetime([_spec["prior"][0]], unit="ms", utc=True))
            _s = _pd.concat([_pd.to_numeric(_p, errors="coerce"), _s.tz_convert("UTC") if len(_s) else _s])
        _s = _mask(_s, _spec.get("mask"))
        _raw[_name] = _s
        _usual[(_name, None)] = _spec.get("usual")
        if _spec.get("scale") is not None:
            _s = _s * _spec["scale"] + _spec["offset"]
        if _spec.get("maxv"):  # the register's maxVal, from its record: rise_days books a rollover by it
            _s.attrs["maxVal"] = _spec["maxv"]
        _fr[_name] = _s
    _dec = []
    for _s in _fr.values():  # each input's own decimals (0 to 6): the default output precision builds on them
        _v = _pd.DataFrame(_s).stack().dropna().to_numpy()[:5000] if len(_s) else []
        if len(_v):
            _dec.append(next((k for k in range(7) if _np.allclose(_v, _np.round(_v, k), rtol=0, atol=1e-9)), 6))
    if FOLD == "expr":  # the expression folds: its inputs as they are, in the site's zone
        _frame = _pd.DataFrame()
        for _k, _s in list(_fr.items()):
            if isinstance(_s, _pd.Series) and len(_s):
                _fr[_k] = _s.sort_index().tz_convert(TZ)
    else:
        _frame = _pd.DataFrame(_fr)
    if FOLD != "expr" and len(_frame.index):
        _frame.index = _pd.DatetimeIndex(_frame.index).tz_convert(TZ)
        if INTERVAL:
            _frame = getattr(_frame.resample("1D" if INTERVAL == "1day" else INTERVAL), FOLD)()
        else:
            _frame = _frame.sort_index().ffill()
    if FOLD == "expr":
        _ns = {**_fr, **PARAMS, **(P or {}), "np": _np, "pd": _pd, "rise_days": rise_days, "held": held, "fn": _FN}
    else:
        _ns = {**{k: _frame[k] if k in _frame else _pd.Series(dtype=float) for k in INPUTS}, **PARAMS, **(P or {}),
               "np": _np, "pd": _pd, "rise_days": rise_days, "held": held, "fn": _FN}
    _given = set(_ns)
    if MODE == "eval":
        _r = eval(EXPR, _ns)
    else:
        exec(EXPR, _ns)
        _r = _ns["result"]
    if isinstance(_r, _pd.DataFrame) and len(_r.columns) == 1:
        _r = _r.iloc[:, 0]
    _booked = dict(getattr(_r, "attrs", {}).get("coverage") or {})  # rise_days' own word on each day's cover
    if not isinstance(_r, _pd.Series):
        _r = _pd.Series(_r, index=_frame.index, dtype=float)
    _r = _pd.to_numeric(_r, errors="coerce").replace([_np.inf, -_np.inf], _np.nan).dropna()
    _idx = _pd.DatetimeIndex(_r.index).tz_convert("UTC")
    _keep = _idx >= _pd.Timestamp(FROM)
    if UNTIL is not None and len(_idx):  # a local day still in progress is partial: left out till it ends
        _loc = _idx.tz_convert(TZ).tz_localize(None).normalize() + _pd.Timedelta(days=1)
        _end = _loc.tz_localize(TZ, ambiguous=False, nonexistent="shift_forward")
        _keep = _keep & _np.asarray(_end <= _pd.Timestamp(UNTIL))
    _r, _idx = _r[_keep], _idx[_keep]
    _prec = PREC if PREC is not None else min(6, (max(_dec) if _dec else 4) + 2)
    _t = _idx.as_unit("ms").asi8
    _out = {"t": _t.tolist(), "v": _r.round(_prec).to_numpy(dtype=float).tolist(), "precision": _prec}
    if INTERVAL and len(_t):  # coverage of each bucket (design E): the worst single input, and members counted
        _loc = _idx.tz_convert(TZ)
        if INTERVAL == "1day":  # the next local midnight; where the clock changes at 00:00, the day's first hour
            _ends = (_loc.tz_localize(None) + _pd.DateOffset(days=1)).tz_localize(
                TZ, ambiguous=_np.ones(len(_loc), dtype=bool), nonexistent="shift_forward").tz_convert("UTC")
        else:
            _ends = (_loc + _pd.Timedelta(INTERVAL)).tz_convert("UTC")
        _e = _ends.as_unit("ms").asi8
        _covs = [_cover(_s, _t, _e, _usual.get((_k, None))) for _k, _s in _raw.items() if isinstance(_s, _pd.Series)]
        if _booked:  # a day booked by rise_days is as whole as it says, as the Energy view has it (one figure)
            _bk = {int(_pd.Timestamp(_k).timestamp() * 1000): _c for _k, _c in _booked.items()}
            _covs = [_np.array([_bk.get(int(_x), 0.0) for _x in _t])]
        _cov = _np.min(_covs, axis=0) if _covs else None
        _okn, _nb = None, None
        _mem = {}
        for _k, _cols in _raw.items():
            if isinstance(_cols, dict):
                for _c, _s in _cols.items():
                    _mem[_c] = _cover(_s, _t, _e, _usual.get((_k, _c)))
        if _mem:  # a member is counted in a bucket once its first reading is before the bucket's end
            _here = {_c: (_e > _first[_c]) if _c in _first else _np.ones(len(_t), dtype=bool) for _c in _mem}
            _nb = _np.sum(list(_here.values()), axis=0)
            _okn = _np.sum([(_m >= QUALITY["min_coverage"]) & _here[_c] for _c, _m in _mem.items()], axis=0)
        _bad = _np.zeros(len(_t), dtype=bool)
        if _cov is not None:
            _bad |= _cov < 0.999
        if _okn is not None:
            _bad |= _okn < _nb
        _w = _np.nonzero(_bad)[0]
        _out["q"] = {"t": _t[_w].tolist(), "cov": [None if _cov is None else round(float(_cov[i]), 3) for i in _w],
                     "ok": [None if _okn is None else int(_okn[i]) for i in _w],
                     "n": [None if _okn is None else int(_nb[i]) for i in _w]}
        if EXPLAIN is not None:
            _out["members"] = {_c: [round(float(x), 3) if h else None for x, h in zip(_m, _here[_c])]
                               for _c, _m in _mem.items()}
            _out["coverage"] = {_k: [round(float(x), 3) for x in _cover(_s, _t, _e, _usual.get((_k, None)))]
                                for _k, _s in _raw.items() if isinstance(_s, _pd.Series)}
    if EXPLAIN is not None:  # what went in and each named step, over [FROM, END), a few hundred values each
        def _pairs(x, n=400):
            if isinstance(x, _pd.DataFrame):
                return {str(c): _pairs(x[c], n) for c in list(x.columns)[:50]}
            if not isinstance(x, _pd.Series):
                try:
                    return float(x)
                except (TypeError, ValueError):
                    return str(x)[:200]
            x = x[(x.index >= _pd.Timestamp(START)) & (x.index < _pd.Timestamp(END))] if len(x) else x
            x = _pd.to_numeric(x, errors="coerce").astype(float)
            return [[int(_pd.Timestamp(i).value // 10**6), None if _np.isnan(v) else round(float(v), 6)]
                    for i, v in list(x.items())[-n:]]
        _out["raw"] = {k: ({c: _pairs(s) for c, s in list(v.items())[:50]} if isinstance(v, dict) else _pairs(v))
                       for k, v in _raw.items()}
        _out["used"] = {k: _pairs(_ns[k]) for k in INPUTS if k in _ns}
        _out["steps"] = {k: _pairs(v) for k, v in _ns.items() if k not in _given and not k.startswith("_")
                         and k != "result" and isinstance(v, (_pd.Series, _pd.DataFrame, int, float))}
    return _out


_out = []
for _job in JOBS:  # one target's span each: a failure is that job's, the others still return
    try:
        _out.append(_one(**_job))
    except Exception as _exc:
        _out.append({"error": f"{type(_exc).__name__}: {_exc}"})
_out
"""
from baler.single.energy import RISES as _RISES

_CALC = _RISES + _CALC
BATCH_SAMPLES = 1_000_000  # input samples per worker call, at most (inputs, frames and results within its 1 GB)


def _iso(ms: int) -> str:
    return datetime.fromtimestamp(ms / 1000, timezone.utc).isoformat()


def _site_tz(app, target_uri: str, row: dict | None = None, sites: dict | None = None) -> str:
    """The IANA zone of the target's site (the target itself if it is a site), whatever tz tag the target carries
    (#503: a day bucket is the site's day, as every page shows it; ranges.record_zone, the one lookup). From the
    bound row's site, with `sites` ({site id: tz}, read once a run), when given; else read."""
    from baler import haystack_api as ha
    from baler.single import ranges

    if row is not None and sites is not None and row.get("site"):
        tz = sites.get(row["site"])
        return ha._iana(tz if isinstance(tz, str) else ha.DEFAULT_TZ)
    ref = ha.uri_to_ref(target_uri)
    rec = (app.backend.read_filter(f"id=={_hq.ref(ref)}", 1) or [None])[0]
    if rec is None:
        return ha._iana(ha.DEFAULT_TZ)
    return ranges.record_zone(app, rec)


USUAL_MIN = 50          # readings a job needs to judge an input's usual interval from its own
USUAL_BACK_MS = 2 * DAY_MS  # else, the two days before it as well


def _maxval(app, uri: str) -> float | None:
    """The point's maxVal tag (a register's rollover point), a positive number, or None."""
    from baler import haystack_api as ha

    rec = (app.backend.read_filter(f"id=={_hq.ref(ha.uri_to_ref(uri))}", 1) or [None])[0]
    v = (rec or {}).get("maxVal")
    v = getattr(v, "val", v)
    return float(v) if isinstance(v, (int, float)) and not isinstance(v, bool) and v > 0 else None


def _usual(conn, uri: str, t: list, a_ms: int) -> float | None:
    """An input's usual interval (the median gap between readings, as silent() judges): from the job's own
    readings when it has enough, else with the two days before them too, so an hour explained alone is judged as
    the engine's longer pieces judge it. None: too few readings to say (the worker judges from what it has)."""
    from baler.single import history

    if len(t) < USUAL_MIN:
        before, _v = history.read_arrays(conn, uri, a_ms - USUAL_BACK_MS, a_ms)
        t = list(before) + list(t)
    if len(t) < 3:
        return None
    gaps = sorted(int(b) - int(a) for a, b in itertools.pairwise(t) if int(b) > int(a))
    return float(gaps[len(gaps) // 2]) if gaps else None


def _lookback(d: dict, reach: dict, tz: str, from_ms: int, first_ms: int) -> int:
    """Where a job's input read starts: far enough back that every output from `from_ms` sees its whole window
    (the reach), its calendar period from the start, or, for a running total, everything."""
    if reach["unbounded"] or reach.get("whole"):
        return min(first_ms, from_ms)
    a = from_ms - max(0 if d.get("interval") else SERIES_PAD_MS, reach["ms"])
    if reach["cal"]:
        a = min(a, _period_start(from_ms, reach["cal"], tz))
    return a


def _job(app, d: dict, row: dict, tz: str, from_ms: int, to_ms: int, start_ms: int | None = None,
         now_ms: int | None = None) -> dict:
    """One target's span as the worker computes it: each input's ref, its unit conversion, and its value as
    the read starts (held forward into it). The read starts at `start_ms` (default: the reach's lookback).
    A KPI's day still in progress at `now_ms` (default: now) is partial: left out unless the calc says include."""
    from baler import haystack_api as ha
    from baler.single import history

    if start_ms is None:
        start_ms = _lookback(d, reach_of(d), tz, from_ms, from_ms)
    pad = from_ms - start_ms
    ins = {}
    paired = edge_paired(d)

    def upto(conn, uri: str) -> int:
        """Where an input's read ends: `to_ms`, or for an edge-paired calc just past the input's first reading
        from `to_ms` on, the other half of the last pair in the span (the rise into the next day's first
        reading belongs to this span's last day when it is labelled at the reading before)."""
        if not paired:
            return to_ms
        nxt = history.next_after(conn, uri, to_ms - 1)
        return to_ms if nxt is None else max(to_ms, nxt + 1)
    now_ms = now_ms or int(time.time() * 1000)
    with app.pool.connection() as conn:  # the inputs' samples go in with the job: no reads back from the worker
        masks = {}
        cover = bool(d.get("interval"))
        if calc_quality.settings(d)["mask_faulted"]:
            masks = {u: [[f["start"], f["end"]] for f in fs] for u, fs in calc_quality.faults(
                conn, calcs.points_of(row), from_ms - pad, to_ms, now_ms).items()}
        for n, b in row["inputs"].items():
            if b.get("energy"):  # the Energy page's program, run over this span for the target's site
                from baler.single import energy

                _res, v = energy.inputs(app, sites=[b["site"]], start=(from_ms - pad) / 1000, end=to_ms / 1000)
                v.pop("_START"), v.pop("_END")
                ins[n] = {"kind": "energy", "vars": v, "template": energy.TEMPLATE}
                continue
            if "points" in b:  # every matching point
                cols = {}
                firsts = {}
                if cover:  # a member counts from its first reading: before it, it wasn't there to report
                    for i in range(0, len(b["points"]), 400):
                        part = b["points"][i:i + 400]
                        firsts.update(conn.execute(f"SELECT uri, first_ts FROM points WHERE uri IN "
                                                   f"({','.join('?' * len(part))})", part).fetchall())
                for uri in b["points"]:
                    c = (b.get("convert_each") or {}).get(uri) or {}
                    a0 = from_ms - pad
                    if paired:  # each column from its own reading before the read starts: its first pair is whole
                        prev = history.value_before(conn, uri, a0)
                        a0 = prev[0] if prev else a0
                    t, v = history.read_arrays(conn, uri, a0, upto(conn, uri))
                    cols[ha.uri_to_ref(uri)] = (t, v, c.get("scale"), c.get("offset"),
                                                _usual(conn, uri, t, from_ms - pad) if cover else None,
                                                firsts.get(uri) if cover else None)
                ins[n] = {"kind": "all", "cols": cols,
                          "masks": {ha.uri_to_ref(u): masks[u] for u in b["points"] if u in masks}}
                continue
            c = b.get("convert") or {}
            p = history.value_before(conn, b["point"], from_ms - pad)
            t, v = history.read_arrays(conn, b["point"], from_ms - pad, upto(conn, b["point"]))
            mv = _maxval(app, b["point"])  # a register's rollover point, for rise_days (one meter, one figure)
            if mv is not None and c.get("scale") is not None:
                mv = mv * c["scale"]  # a span of the register, so no offset: maxVal - before + after scales
            ins[n] = {"ref": ha.uri_to_ref(b["point"]), "scale": c.get("scale"), "offset": c.get("offset"), "maxv": mv,
                      "prior": p if p is not None and isinstance(p[1], (int, float)) else None, "t": t, "v": v,
                      "mask": masks.get(b["point"]), "usual": _usual(conn, b["point"], t, from_ms - pad) if cover else None}
    until = None
    if d["shape"] == "kpi" and (d.get("quality") or {}).get("partial", "exclude") == "exclude":
        until = _iso(now_ms)
    return {"INPUTS": ins, "TZ": tz, "START": _iso(from_ms - pad), "END": _iso(to_ms), "FROM": _iso(from_ms),
            "UNTIL": until, "OUTPUT": row.get("output")}


# One worker call's limit, wall clock and CPU, enforced from outside the worker (the parent kills its process
# group at the wall limit; RLIMIT_CPU kills it at the CPU one). A pending version is held to a much shorter
# one than a live calc: hitting it fails the version at once, with this message.
LIVE_CALL_S = float(os.environ.get("BALER_CALC_CALL_S", "120"))  # a catch-up goes on over calls and passes
STAGE_CALL_S = float(os.environ.get("BALER_CALC_STAGE_CALL_S", "60"))
FAST_CALL_S = float(os.environ.get("BALER_CALC_FAST_CALL_S", "30"))  # in the fast lane: past it, a suspect
# A calc whose last worker call hit a limit (fast or slow lane) is a suspect. It runs after every healthy calc,
# once more, and is switched off if it hits a limit again: with the live limit if what it hit was the fast lane's
# (one call of a heavy catch-up can take more than 30 s: slow, not wrong; on the rig a pack rule did), with this
# short one if it hit the live limit already. In its own worker (SUSPECT_WORKER, the default) a suspect holds up
# no healthy calc; without, it runs last in the slow lane. The suspect worker takes one suspect a pass, proven calcs
# (a finished run before) first, and gives the live limit only to them: a calc that has never finished a run gets
# SUSPECT_CALL_S. So a healthy calc's retry waits for at most one call in flight: SUSPECT_CALL_S behind calcs that
# never finished, LIVE_CALL_S behind another proven one.
SUSPECT_CALL_S = float(os.environ.get("BALER_CALC_SUSPECT_CALL_S", str(FAST_CALL_S)))
SUSPECT_WORKER = os.environ.get("BALER_CALC_SUSPECT_WORKER", "1") != "0"
SLOW_SHARE_S = float(os.environ.get("BALER_CALC_SLOW_SHARE_S", "60"))  # a slow-lane calc's time a pass
OVER_LIMIT = "went over its limit"
_CALL = threading.local()
_UNBATCHED: dict = {}  # lane: True when its last pass's batch of rules hit its limit (tick)


def call_limit() -> tuple[float, str]:
    """This thread's worker-call limit and the setting that names it (set by run_calc for a staged run)."""
    return getattr(_CALL, "limit", None) or (LIVE_CALL_S, "BALER_CALC_CALL_S")


def over_limit(res: dict) -> str | None:
    """A console result that a limit stopped: the plain message to record, or None."""
    err = str(res.get("error") or "")
    if res.get("ok"):
        return None
    if err.startswith("MemoryError"):  # (the words MemoryError stay: compute_many halves a batch on them)
        from baler.single.script import MEM_MB

        return (f"stopped: one worker call {OVER_LIMIT} of memory, {MEM_MB} MB (BALER_SCRIPT_MEM_MB): "
                f"MemoryError. The expression holds too much at once")
    if not (err.startswith("TimeoutError") or "CPU time limit" in err or "process ended" in err):
        return None
    lim, name = call_limit()
    return (f"stopped: one worker call {OVER_LIMIT} of {lim:g} s ({name}); the expression loops, waits or "
            f"computes too much ({err[:120]})")


def compute_many(app, d: dict, jobs: list[dict], params: dict | None = None) -> list[dict]:
    """The expression over each job (from _job), in one worker call: {"t", "v", "precision"} or {"error"}
    each, in order. Nothing stored."""
    expr = d["expr"]
    try:
        compile(expr, "<calc>", "eval")
        mode = "eval"
    except SyntaxError:
        mode = "exec"
    p = {k: v["default"] for k, v in d["params"].items()}
    p.update(params or {})
    lim = call_limit()[0]
    from baler.single import history

    out = next((j["OUTPUT"] for j in jobs if (j.get("OUTPUT") or "").startswith("urn:point:calc/")), None)
    who = f"calc {out.split('/')[1]}" if out else f"calc {d.get('name') or 'unsaved'}"
    sent = [{k: v for k, v in j.items() if k != "OUTPUT"} for j in jobs]  # the job's output names who writes only
    with history.own(who):  # what the expression writes is the calc's
        res = app.console.run(_CALC, None, wall_s=lim, cpu_s=max(1, int(lim)), variables={
            "JOBS": sent, "PARAMS": p, "EXPR": expr, "MODE": mode, "INTERVAL": d.get("interval"),
            "FOLD": d.get("fold") or "mean", "PREC": d.get("precision"), "QUALITY": calc_quality.settings(d)})
    if over_limit(res):
        return [{"error": over_limit(res)}] * len(jobs)
    if not res.get("ok"):
        return [{"error": res.get("error") or "failed"}] * len(jobs)
    v = res.get("value")
    if not isinstance(v, list) or len(v) != len(jobs):
        return [{"error": "the worker gave no answer"}] * len(jobs)
    # a MemoryError the expression met (RLIMIT_DATA) is the same limit as the watchdog's: said so
    return [{"error": over_limit({"ok": False, "error": g["error"]})} if isinstance(g, dict)
            and str(g.get("error", "")).startswith("MemoryError") else g for g in v]


def compute(app, d: dict, row: dict, tz: str, from_ms: int, to_ms: int, params: dict | None = None) -> dict:
    """The expression over [from_ms, to_ms) for one bound target (Explain and previews)."""
    return compute_many(app, d, [_job(app, d, row, tz, from_ms, to_ms)], params)[0]


def _samples(conn, uris: list[str], a: int, b: int) -> int:
    """About how many samples the points hold in [a, b): whole chunks counted, cheaply."""
    ids = list(conn.point_ids(uris).values())
    if not ids:
        return 0
    q = ",".join("?" * len(ids))
    n = conn.execute(f"SELECT coalesce(sum(n), 0) FROM chunks WHERE p IN ({q}) AND c0 < ? AND t1 >= ?",
                     (*ids, b, a)).fetchone()[0]
    return n + conn.execute(f"SELECT count(*) FROM hot WHERE p IN ({q}) AND ts >= ? AND ts < ?", (*ids, a, b)).fetchone()[0]


# ------------------------------------------------------------------ outputs, spans, the tick

def ensure_output(app, calc_id: int, d: dict, row: dict, unit: str | None, tz: str) -> str:
    """The output point's record: an ordinary point, `computed` (the Haystack def), `calcId`, in its target's
    site zone, linked to the target. Its tags follow the calc's current version."""
    from rdflib import URIRef

    from baler.ingest import ingest_tags, link_point_to_equip

    zone = "UTC" if tz in ("UTC", "Etc/UTC") else tz.split("/")[-1]
    # a KPI's point takes the KPI's own name, one per site: a dashboard's KPI tile reads them by it
    tags = {"dis": d["name"] if d["shape"] == "kpi" else f"{row['dis']} {d['name']}", "point": True, "his": True, "computed": True, "kind": "Number",
            "calcId": calc_id, "tz": zone}
    if unit:
        tags["unit"] = unit
    if d["shape"] == "kpi":
        tags["kpi"] = True
    seen = app.__dict__.setdefault("_calc_outputs", {})  # what this process last wrote for each output
    key = json.dumps(tags, sort_keys=True)
    if seen.get(row["output"]) == key:
        return row["output"]  # unchanged: writing the graph again would only make every reader re-index
    uri = ingest_tags(app.store, row["output"][len("urn:point:"):], tags)
    link_point_to_equip(app.store, uri, URIRef(row["target"]))
    seen[row["output"]] = key
    return str(uri)


def drop_output(app, calc_id: int, target: str) -> str:
    """One target's output gone, as if the calc had never bound it (the calc keeps its other targets): the
    output point's record, its history and quality, the target's span and failures, and this process's note
    of what it last wrote there (so a later bind writes the record again). Returns the output's URI."""
    from baler import record_edit
    from baler.single import history

    out = calcs.output_of(app, calc_id, target)
    record_edit.delete_record(app.store, out)
    app.__dict__.get("_calc_outputs", {}).pop(out, None)
    with app.pool.connection() as conn:
        history.delete_point_history(conn, out)
        with conn.transaction():
            conn.execute("DELETE FROM calc_spans WHERE calc_id = ? AND target = ?", (calc_id, target))
            conn.execute("DELETE FROM calc_failed WHERE calc_id = ? AND target = ?", (calc_id, target))
            conn.execute("DELETE FROM calc_quality WHERE uri = ?", (out,))
    return out


def _bucket_ms(d: dict) -> int:
    return calcs.INTERVALS[d["interval"]] * 1000 if d.get("interval") else 0


def _floor(ms: int, d: dict, tz: str) -> int:
    """`ms` down to the start of its bucket: the local day for a daily calc, else the interval."""
    if not d.get("interval"):
        return ms
    if d["interval"] == "1day":
        from zoneinfo import ZoneInfo

        t = datetime.fromtimestamp(ms / 1000, ZoneInfo(tz))
        return int(t.replace(hour=0, minute=0, second=0, microsecond=0).timestamp() * 1000)
    b = _bucket_ms(d)
    return ms - ms % b


def _ceil(ms: int, d: dict, tz: str) -> int:
    """`ms` up to the end of its bucket (a sample time with no interval: just past it)."""
    if not d.get("interval"):
        return ms + 1
    f = _floor(ms, d, tz)
    if d["interval"] != "1day":
        return f + _bucket_ms(d)
    return _period_end(f, "day", tz)


def _period_start(ms: int, period: str, tz: str) -> int:
    """The start of the local day, week (Monday), month, quarter or year holding `ms`, in the site's zone."""
    from zoneinfo import ZoneInfo

    z = ZoneInfo(tz)
    t = datetime.fromtimestamp(ms / 1000, z).replace(hour=0, minute=0, second=0, microsecond=0, tzinfo=None)
    if period == "week":
        t = t - timedelta(days=t.weekday())
    elif period == "month":
        t = t.replace(day=1)
    elif period == "quarter":
        t = t.replace(day=1, month=(t.month - 1) // 3 * 3 + 1)
    elif period == "year":
        t = t.replace(day=1, month=1)
    return int(t.replace(tzinfo=z).timestamp() * 1000)


def _period_end(ms: int, period: str, tz: str) -> int:
    """The end (the next period's start) of the local period holding `ms`."""
    from zoneinfo import ZoneInfo

    z = ZoneInfo(tz)
    t = datetime.fromtimestamp(_period_start(ms, period, tz) / 1000, z).replace(tzinfo=None)
    if period == "day":
        t = t + timedelta(days=1)
    elif period == "week":
        t = t + timedelta(days=7)
    else:
        k = {"month": 1, "quarter": 3, "year": 12}[period]
        m = t.month - 1 + k
        t = t.replace(year=t.year + m // 12, month=m % 12 + 1)
    return int(t.replace(tzinfo=z).timestamp() * 1000)


def _order(app) -> list[tuple[int, dict]]:
    """Enabled calcs, each after the calcs it reads."""
    with app.pool.connection() as conn:
        rows = conn.execute("SELECT c.id, v.definition FROM calcs c JOIN calc_versions v ON v.calc_id = c.id "
                            "AND v.version = c.version WHERE c.enabled = 1 ORDER BY c.id").fetchall()
    defs = {cid: json.loads(x) for cid, x in rows}
    out, done = [], set()

    def visit(c, stack=()):
        if c in done or c not in defs or c in stack:
            return
        for dep in sorted(calcs._deps(defs[c])):
            visit(dep, (*stack, c))
        done.add(c)
        out.append((c, defs[c]))

    for c in defs:
        visit(c)
    return out


def _snap(ms: int, d: dict, tz: str, reach: dict) -> int:
    """Where a recompute holding `ms` starts: its bucket's start (_floor); with no interval, the start of each bin
    the expression stamps its outputs at (a resample or to_period: the month, the day, the hour holding `ms`), so
    a bin's output, stamped before the change, is recomputed too (review of fbe78e4, H3)."""
    lo = _floor(ms, d, tz)
    if d.get("interval"):
        return lo
    for kind, v, *early in reach.get("bins") or ():
        if kind == "cal":  # the period's start; for a bin anchored at the period's end or labelled at its left
            start = _period_start(ms, v, tz)  # edge (resample('W', label='left')), from the period before's last day
            lo = min(lo, _period_start(start - 1, "day", tz) if early and early[0] else start)
        else:  # a rule that divides an hour: from the local midnight, as pandas' bins start; from the reading
            day = _period_start(ms - 1, "day", tz)  # before, as a bin closed on the right holds its right edge
            lo = min(lo, day + (ms - 1 - day) // v * v)
    return lo


def edge_paired(d: dict) -> bool:
    """Whether an output period can depend on readings either side of its edge: the expression is handed the
    readings themselves (fold "expr"), so it can pair a reading with the one before or after it (a register's
    rise labelled at the reading before, a diff, a rate, an integral), and that pair can straddle a day. A change
    at T then moves the period holding the reading before T as well as the one holding the reading after it. A
    fold to buckets first (mean, max ...) looks at one bucket's readings at a time and needs none of this."""
    return d.get("shape") != "periods" and d.get("fold") == "expr"


def _spans(d: dict, tz: str, first: int, end: int, span, dirty, reach: dict,
           before_new: int | None = None) -> list[tuple[int, int]]:
    """What to compute for one target, as [start, end) ranges in order, none overlapping:
    - with nothing computed yet, everything its inputs have;
    - the new data past the watermark, from the start of the last bucket (it may have been partial), if the
      inputs have anything newer than the watermark; for an edge-paired calc (edge_paired) from the bucket of
      `before_new`, the inputs' last reading before the new data, if earlier: the new reading pairs with it;
    - each late write or delete (`dirty`: (from, until), until being where the change stops counting: the
      changed input's next sample when inputs are held forward or edge-paired, else just past the change; from
      being the reading before the change for an edge-paired calc), from its bucket through the calc's reach
      after `until`: the following window, the rest of the calendar period, or to the end for a running total."""
    if span is None or (reach.get("whole") and (dirty or end > int(span[1] * 1000))):
        return [(_snap(first, d, tz, reach), end)] if end > first else []
    s1 = int(span[1] * 1000)
    want = []
    if end > s1:
        lo = _floor(s1 - (_bucket_ms(d) or 1), d, tz) if d.get("interval") else (
            _snap(s1 - 1, d, tz, reach) if reach.get("bins") else s1)
        if before_new is not None:
            lo = min(lo, _snap(max(int(before_new), first), d, tz, reach))
        want.append((lo, end))
    for a, until in dirty:
        lo = _snap(max(int(a), first), d, tz, reach)
        if reach["unbounded"]:
            hi = end
        else:
            hi = int(until) + reach["ms"]
            if reach["cal"]:
                hi = max(hi, _period_end(int(until) - 1, reach["cal"], tz))
            hi = min(end, _ceil(hi - 1, d, tz))
        if hi > lo:
            want.append((lo, hi))
    want.sort()
    out: list[list[int]] = []
    for lo, hi in want:
        if out and lo <= out[-1][1]:
            out[-1][1] = max(out[-1][1], hi)
        else:
            out.append([lo, hi])
    return [(lo, hi) for lo, hi in out]


def stage_uri(calc_id: int, version: int, output: str) -> str:
    """Where version `version`'s values for an output are kept while it isn't the live one (calc_versions):
    a history point with no record, so nothing lists or reads it but the calc's own versions."""
    return f"urn:calcstage:{calc_id}/{version}/{output}"


def _staging(conn, calc_id: int, version: int) -> bool:
    """Whether version `version` is still being staged: its staging points are there to be written to."""
    st = conn.execute("SELECT state FROM calc_stage WHERE calc_id = ? AND version = ? AND kind = 'pending'",
                      (calc_id, version)).fetchone()
    return bool(st) and st[0] in ("staging", "ready")


def _span_of(conn, calc_id: int, target: str, stage: int | None):
    if stage is None:
        return conn.execute("SELECT start_ts, end_ts FROM calc_spans WHERE calc_id = ? AND target = ?",
                            (calc_id, target)).fetchone()
    return conn.execute("SELECT start_ts, end_ts FROM calc_stage_spans WHERE calc_id = ? AND version = ? AND target = ?",
                        (calc_id, stage, target)).fetchone()


def _seen_of(conn, calc_id: int, stage: int | None) -> int:
    if stage is None:
        return conn.execute("SELECT dirty_seen FROM calcs WHERE id = ?", (calc_id,)).fetchone()[0]
    return conn.execute("SELECT dirty_seen FROM calc_stage WHERE calc_id = ? AND version = ?", (calc_id, stage)).fetchone()[0]


def run_calc(app, calc_id: int, d: dict, now_ms: int | None = None, deadline: float | None = None,
             pre: dict | None = None, stage: int | None = None) -> dict:
    """_run_calc under the calc's lock (calc_versions.lock): an accept, reject or rollback never lands in the
    middle of a run. Live, the definition is read again under the lock, so a run started before an accept is
    the accepted version's; staged, a version accepted or rejected meanwhile isn't run."""
    from baler.single import calc_versions

    if stage is not None:  # staged: under the version's own lock, never the calc's (a live run, or an accept
        # of another version, never waits on it), with the short limit per worker call
        _CALL.limit = (STAGE_CALL_S, "BALER_CALC_STAGE_CALL_S")
        try:
            with calc_versions.stage_lock(calc_id):
                with app.pool.connection() as conn:
                    st = conn.execute("SELECT state FROM calc_stage WHERE calc_id = ? AND version = ? AND kind = 'pending'",
                                      (calc_id, stage)).fetchone()
                if not st or st[0] not in ("staging", "ready"):
                    return {"targets": 0, "rows": 0, "skipped": [], "errors": [], "behind": False, "catchup": False,
                            "idle": True}
                return _run_calc(app, calc_id, d, now_ms, deadline, pre, stage)
        finally:
            _CALL.limit = None
    with calc_versions.lock(calc_id):
        with app.pool.connection() as conn:
            if stage is None:
                row = conn.execute("SELECT v.definition FROM calcs c JOIN calc_versions v ON v.calc_id = c.id "
                                   "AND v.version = c.version WHERE c.id = ?", (calc_id,)).fetchone()
                if row:
                    d = json.loads(row[0])
                why = calcs.untrusted(d)
                if why:  # not run (tick says so); what it stored is marked where it is shown
                    return {"targets": 0, "rows": 0, "skipped": [], "errors": [], "behind": False, "catchup": False,
                            "idle": True, "not_trusted": why}
            else:
                st = conn.execute("SELECT state FROM calc_stage WHERE calc_id = ? AND version = ? AND kind = 'pending'",
                                  (calc_id, stage)).fetchone()
                if not st or st[0] not in ("staging", "ready"):
                    return {"targets": 0, "rows": 0, "skipped": [], "errors": [], "behind": False, "catchup": False,
                            "idle": True}
        out = _run_calc(app, calc_id, d, now_ms, deadline, pre, stage)
        if stage is None:  # a target computed again from sound inputs up to where it was: shown again
            calcs.lift(app, calc_id, out)
        return out


def _run_calc(app, calc_id: int, d: dict, now_ms: int | None = None, deadline: float | None = None,
              pre: dict | None = None, stage: int | None = None) -> dict:
    """Bring one calc's outputs up to date. {"targets", "rows" (output samples that changed), "skipped": [...],
    "errors": [...], "behind": work left}. Past `deadline` (time.time()) it stops between worker calls: what
    is done is kept, the rest (and the late writes it hadn't read) is the next run's.
    `stage`: a version computed beside the live one (calc_versions): `d` is that version's definition, its
    values go to its staging points (stage_uri) and its watermarks to calc_stage_spans; the live outputs are
    untouched."""
    from baler.single import calc_versions, history

    if d["shape"] == "periods":  # a rule: judged by the rules' own replay over the spans it needs
        from baler.single import calc_periods

        return calc_periods.run(app, calc_id, d, now_ms, deadline, pre, stage=stage)
    now_ms = now_ms or int(time.time() * 1000)
    if calcs.waits(app, calc_id):  # its noting not written yet, the writer that holds the database still on it
        return {"targets": 0, "rows": 0, "skipped": [], "errors": [], "behind": True, "catchup": False}
    if stage is None:
        with app.pool.connection() as conn:
            part = calc_versions.accepting(conn, calc_id)
        if part:  # its targets are of two versions until the accept is finished: nothing computed meanwhile
            return {"targets": 0, "rows": 0, "skipped": [], "errors": [], "behind": True, "catchup": False}
    bound = calcs.bind(app, d, calc_id)
    pv = calc_params.values(app, calc_id, d)  # each target's overrides
    if stage is None:  # an input got its first reading or was tagged in or out: what wasn't judged, again
        ins = {r["target"]: calcs.points_of(r) for r in bound["bound"] if not r["problems"]}
        with app.pool.connection() as conn, conn.transaction():
            if calc_failed.inputs_changed(conn, calc_id, sorted({u for us in ins.values() for u in us})):
                calc_failed.retry(conn, calc_id, ins, "its points changed")
    with app.pool.connection() as conn:
        seen = _seen_of(conn, calc_id, stage)
        top = conn.execute("SELECT coalesce(max(id), 0) FROM dirty_log").fetchone()[0]
        version = stage if stage is not None else conn.execute("SELECT version FROM calcs WHERE id = ?",
                                                               (calc_id,)).fetchone()[0]
    rows, skipped, errors = 0, [], []
    work: dict[str, dict] = {}
    reach = reach_of(d)
    held = not d.get("interval")
    paired = edge_paired(d)
    sites = None
    for row in bound["bound"]:
        if row["problems"]:
            skipped.append({"target": row["target"], "why": row["problems"]})
            continue
        unit, problem = output_unit(d, row)
        if problem:
            skipped.append({"target": row["target"], "why": [problem]})
            continue
        if sites is None:
            sites = {str(x["id"].id): x.get("tz") for x in app.backend.read_filter("site", None)}
        tz = _site_tz(app, row["target"], row, sites)
        pts = calcs.points_of(row)
        with app.pool.connection() as conn:
            ids = conn.point_ids(pts)
            ends = conn.execute(f"SELECT min(first_ts), max(last_ts) FROM points WHERE uri IN ({','.join('?' * len(pts))})",
                                pts).fetchone()
            span = _span_of(conn, calc_id, row["target"], stage)
            if span and stage is None and not calc_params.same(conn.execute(
                    "SELECT params_hash FROM calc_spans WHERE calc_id = ? AND target = ?", (calc_id, row["target"])
            ).fetchone()[0], pv.get(row["target"])):
                span = None  # its overrides changed since: recomputed over everything, as a new target is
            dirty = []
            before_new = None
            if ids and span:
                q = ",".join("?" * len(ids))
                uri_of = {v: k for k, v in ids.items()}
                masking = "" if calc_quality.settings(d)["mask_faulted"] else "AND mask = 0 "
                for p, a, b in conn.execute(f"SELECT p, from_ms, coalesce(to_ms, from_ms) FROM dirty_log WHERE id > ? "
                                            f"AND id <= ? {masking}AND p IN ({q})", (seen, top, *ids.values())).fetchall():
                    a, b = int(a), int(b)
                    if paired:  # the reading either side pairs with the changed ones: from the one before, until
                        nxt = history.next_after(conn, uri_of[p], b)  # just past the one after (or to the end)
                        prev = history.value_before(conn, uri_of[p], a)
                        dirty.append((prev[0] if prev else a, nxt + 1 if nxt is not None else now_ms))
                        continue
                    # held forward, a changed sample counts until the input's next one (None: to the end)
                    until = (history.next_after(conn, uri_of[p], b) or now_ms) if held else b + 1
                    dirty.append((a, until))
            if paired and span and ends[1] is not None and min(now_ms, int(ends[1]) + 1) > int(span[1] * 1000):
                s1 = int(span[1] * 1000)  # new data: it pairs with its input's last reading before it. Only the
                # inputs with new data count (review of fbe78e4, M6): a dead input's last reading, weeks back,
                # would pull every pass's recompute back to it
                live = [u for u, last in conn.execute(f"SELECT uri, last_ts FROM points WHERE uri IN "
                                                      f"({','.join('?' * len(ids))})", list(ids)).fetchall()
                        if last is not None and int(last) >= s1]
                olds = [x[0] for x in (history.value_before(conn, u, s1) for u in live) if x]
                before_new = min(olds) if olds else None
        if ends[0] is None:
            if dirty:  # its inputs' history was deleted, all of it: so is what was computed from it (whole
                # buckets and days included, which a span-by-span delete left at the edges)
                out = row["output"] if stage is None else stage_uri(calc_id, stage, row["output"])
                with app.pool.connection() as conn:
                    history.delete_point_history(conn, out)
            skipped.append({"target": row["target"], "why": ["no history in its inputs yet"]})
            continue
        first, end = int(ends[0]), min(now_ms, int(ends[1]) + 1)
        spans = _spans(d, tz, first, end, span, dirty, reach, before_new)
        if not spans:
            continue
        uri = ensure_output(app, calc_id, d, row, unit, tz) if stage is None else stage_uri(calc_id, stage, row["output"])
        work[row["target"]] = {"row": row, "uri": uri, "unit": unit, "span": span, "spans": spans, "pieces": [], "ok": True,
                               "first": first, "tz": tz}
        for lo, hi in spans:
            a = lo
            while a < hi:
                b = hi if reach.get("whole") else min(hi, a + PIECE_MS)  # a whole-series calc: one piece
                if b < hi:  # a piece ends on a bucket boundary: no bucket is written half-computed
                    b = max(_floor(b, d, tz), a + (_bucket_ms(d) or DAY_MS))
                work[row["target"]]["pieces"].append((a, b, tz))
                a = b
    # every piece of every target, a batch of them per worker call
    queue = [(t, a, b, tz) for t, w in work.items() for a, b, tz in w["pieces"]]
    behind = False
    batch_limit = [10**9]  # jobs per worker call: halved for this run when one ran out of memory
    # catching up (a target with nothing computed yet, or more than a day to compute), unless recomputing
    # everything is what this calc always does
    catchup = not reach.get("whole") and any(w["span"] is None or any(hi - lo > DAY_MS for lo, hi in w["spans"])
                                             for w in work.values())
    while queue:
        if deadline is not None and time.time() > deadline:
            behind = True
            for t, *_rest in queue:
                work[t]["ok"] = False  # unfinished: its span stays, so the next run starts where this stopped
            break
        batch, size = [], 0
        with app.pool.connection() as conn:
            while queue:
                t, a, b, tz = queue[0]
                n = _samples(conn, calcs.points_of(work[t]["row"]),
                             _lookback(d, reach, tz, a, work[t]["first"]), b)
                if batch and (size + n > BATCH_SAMPLES or len(batch) >= batch_limit[0]):
                    break
                batch.append(queue.pop(0))
                size += n
        jobs = [{**_job(app, d, work[t]["row"], tz, a, b, _lookback(d, reach, tz, a, work[t]["first"]), now_ms),
                 "P": pv.get(t) or {}} for t, a, b, tz in batch]
        results = compute_many(app, d, jobs)
        if len(batch) > 1 and all("MemoryError" in str(g.get("error", "")) for g in results):
            half = len(batch) // 2  # too much for one worker: the two halves again, at the front of the queue
            queue[:0] = batch[:half] + batch[half:]
            batch_limit[0] = max(1, half)
            continue
        for (t, a, b, _tz), got in zip(batch, results):
            w = work[t]
            if not w["ok"]:
                continue
            if "error" in got:  # not computed: its old values stay, and the time is recorded as not judged
                errors.append({"target": t, "error": got["error"]})
                w["ok"] = False
                with app.pool.connection() as conn, conn.transaction():
                    calc_failed.record(conn, calc_id, version, stage is not None, t, calc_failed.ERROR, a / 1000,
                                       b / 1000, 1, got["error"])
                continue
            with app.pool.connection() as conn, conn.transaction():
                if stage is not None and not _staging(conn, calc_id, stage):
                    # accepted, rejected, replaced, expired or failed since this run began (another process,
                    # whose reject this run's lock does not hold back): its staging is gone, and so is this write.
                    # Read in the write's own transaction (BEGIN IMMEDIATE): never a point made again for it (#425)
                    w["ok"] = False
                    continue
                calc_failed.judged(conn, calc_id, version, stage is not None, t, a / 1000, b / 1000)
                rows += _replace(conn, w["uri"], a, b, got, w["unit"])
                if d.get("interval"):
                    calc_quality.replace(conn, w["uri"], a, b, got.get("q"))
    for t, w in work.items():
        if not w["ok"]:
            continue
        span, spans = w["span"], w["spans"]
        s0 = min(spans[0][0], int(span[0] * 1000)) if span else spans[0][0]
        s1 = max(spans[-1][1], int(span[1] * 1000)) if span else spans[-1][1]
        if calc_due.partial_day(d):  # the day in progress was left out: computed from its start once it has ended,
            s1 = max(s0, min(s1, _floor(now_ms, d, w["tz"])))  # with or without a new sample (calc_due's clock)
        with app.pool.connection() as conn:
            if stage is not None:
                conn.execute("INSERT OR REPLACE INTO calc_stage_spans (calc_id, version, target, start_ts, end_ts, "
                             "params_hash) VALUES (?, ?, ?, ?, ?, ?)",
                             (calc_id, stage, t, s0 / 1000, s1 / 1000, calc_params.hash_of(pv.get(t))))
                continue
            conn.execute("DELETE FROM calc_spans WHERE calc_id = ? AND target = ?", (calc_id, t))
            conn.execute("INSERT INTO calc_spans (calc_id, target, start_ts, end_ts, version, params_hash) "
                         "VALUES (?, ?, ?, ?, (SELECT version FROM calcs WHERE id = ?), ?)",
                         (calc_id, t, s0 / 1000, s1 / 1000, calc_id, calc_params.hash_of(pv.get(t))))
    if not behind and not errors:  # a target that failed has late writes still to read: none are passed over
        with app.pool.connection() as conn:
            if stage is None:
                conn.execute("UPDATE calcs SET dirty_seen = ? WHERE id = ?", (top, calc_id))
            else:
                conn.execute("UPDATE calc_stage SET dirty_seen = ? WHERE calc_id = ? AND version = ?",
                             (top, calc_id, stage))
    return {"targets": bound["targets"], "rows": rows, "skipped": skipped, "errors": errors, "behind": behind,
            "catchup": catchup, "work": {t: [list(s) for s in w["spans"]] for t, w in work.items()}}


def _replace(conn, uri: str, a: int, b: int, got: dict, unit: str | None) -> int:
    from baler.single import history

    # a bucket's sample is stamped at its start: everything stamped in [a, b) is this run's to replace
    return history.replace_point_range(conn, uri, a, b, got["t"], got["v"], unit)


def verify_skip(app, calc_id: int, d: dict, now_ms: int | None = None) -> dict:
    """The safety net for a calc judged not due (calc_due): each target's recent values (the last VERIFY_S, from
    the start of its bucket; everything for a whole-series calc) computed again from scratch and compared with
    what is stored, which is what skipping left. A difference is an engine error (recorded by the caller) and is
    repaired with the full result. {"targets", "compared", "differences": [{"target", "count", "first", "last"}],
    "errors", "rows" (0), "behind" (False)}."""
    from baler.single import calc_versions, history

    now_ms = now_ms or int(time.time() * 1000)
    out = {"targets": 0, "compared": 0, "differences": [], "errors": [], "rows": 0, "skipped": [], "behind": False,
           "catchup": False, "due": False}
    with calc_versions.lock(calc_id):
        with app.pool.connection() as conn:  # the live definition, read under the lock as run_calc does
            row = conn.execute("SELECT v.definition, c.dirty_seen FROM calcs c JOIN calc_versions v ON v.calc_id = c.id "
                               "AND v.version = c.version WHERE c.id = ?", (calc_id,)).fetchone()
            top = conn.execute("SELECT coalesce(max(id), 0) FROM dirty_log").fetchone()[0]
        if row is None or json.loads(row[0]) != d:  # changed since the pass began: due, not checked
            out["due"] = True
            return out
        seen = row[1]
        reach = reach_of(d)
        bound = calcs.bind(app, d, calc_id)
        pv = calc_params.values(app, calc_id, d)
        sites = {str(x["id"].id): x.get("tz") for x in app.backend.read_filter("site", None)}
        jobs, rows = [], []
        for row in bound["bound"]:
            if row["problems"] or output_unit(d, row)[1]:
                continue
            pts = calcs.points_of(row)
            with app.pool.connection() as conn:
                span = _span_of(conn, calc_id, row["target"], None)
                first = conn.execute(f"SELECT min(first_ts) FROM points WHERE uri IN ({','.join('?' * len(pts))})",
                                     pts).fetchone()[0]
            if not span or first is None:
                continue
            tz = _site_tz(app, row["target"], row, sites)
            s0, s1 = int(span[0] * 1000), int(span[1] * 1000)
            a = s0 if reach.get("whole") else max(s0, _floor(s1 - int(calc_due.VERIFY_S * 1000) - 1, d, tz))
            if s1 <= a:
                continue
            jobs.append({**_job(app, d, row, tz, a, s1, _lookback(d, reach, tz, a, int(first)), now_ms),
                         "P": pv.get(row["target"]) or {}})
            rows.append((row, a, s1))
        out["targets"] = len(rows)
        if not jobs:
            return out

        def moved(after: int, ends: bool) -> bool:
            """A write on its points since `after` (or new data past a span): the inputs moved under the check."""
            pts = sorted({u for r, _a, _b in rows for u in calcs.points_of(r)})
            with app.pool.connection() as conn:
                ids = list(conn.point_ids(pts).values())
                q = ",".join("?" * len(ids))
                if ids and conn.execute(f"SELECT 1 FROM dirty_log WHERE id > ? AND p IN ({q}) LIMIT 1",
                                        (after, *ids)).fetchone():
                    return True
                if ends:
                    for r, _a, b in rows:
                        ps = calcs.points_of(r)
                        mx = conn.execute(f"SELECT max(last_ts) FROM points WHERE uri IN ({','.join('?' * len(ps))})",
                                          ps).fetchone()[0]
                        if mx is not None and min(now_ms, int(mx) + 1) > b:
                            return True
            return False

        if moved(seen, False):
            out["due"] = True
            return out
        results = compute_many(app, d, jobs)
        if moved(top, True):  # live ingest during the check: due, and no verdict on the skip
            out["due"] = True
            return out
        for (row, a, b), got in zip(rows, results):
            if "error" in got:
                out["errors"].append({"target": row["target"], "error": got["error"]})
                continue
            uri = row["output"]
            with app.pool.connection() as conn:
                ts, vals = history.read_arrays(conn, uri, a, b)
            stored = dict(zip((int(t) for t in ts), history._as_list(vals)))
            full = dict(zip((int(t) for t in got["t"]), got["v"]))
            diff = sorted(t for t in stored.keys() | full.keys() if not _same(stored.get(t), full.get(t)))
            out["compared"] += len(stored.keys() | full.keys())
            if diff:
                out["differences"].append({"target": row["target"], "count": len(diff), "first": _iso(diff[0]),
                                           "last": _iso(diff[-1])})
                unit, _problem = output_unit(d, row)
                with app.pool.connection() as conn, conn.transaction():
                    _replace(conn, uri, a, b, got, unit)
                    if d.get("interval"):
                        calc_quality.replace(conn, uri, a, b, got.get("q"))
    return out


def _same(x, y) -> bool:
    if isinstance(x, float) and isinstance(y, float) and math.isnan(x) and math.isnan(y):
        return True
    return x == y


PASS_S = float(os.environ.get("BALER_CALC_PASS_S", "30"))    # the fast lane's budget for one pass
SHARE_S = float(os.environ.get("BALER_CALC_SHARE_S", "5"))    # a calc that takes longer runs in the slow lane
WARN_S = 10.0                                                   # a refresh dearer than this is warned of at save


def refresh_s(d: dict) -> int:
    """How often the calc runs: what it declares (`refresh`, seconds), else every pass (60 s); a calc that
    recomputes its whole history each time, hourly (daily for a daily fold)."""
    if d.get("refresh"):
        return int(d["refresh"])
    if reach_of(d).get("whole"):
        return 86_400 if d.get("interval") == "1day" else 3600
    return 60


def _proven(conn, cid: int) -> bool:
    """It has finished a run before: a limit hit is more likely a heavy moment than a loop."""
    return conn.execute("SELECT 1 FROM calc_runs WHERE calc_id = ? AND ok = 1 LIMIT 1", (cid,)).fetchone() is not None


def _suspect_limit(app, cid: int) -> tuple[float, str]:
    """A suspect's one more try: the live limit if what it hit was only the fast lane's and it has finished runs
    before (a heavy catch-up can need more than 30 s in one call: slow, not wrong), else the short limit: one that
    hit the live limit already, or has never finished a run."""
    with app.pool.connection() as conn:
        last = conn.execute("SELECT error FROM calc_runs WHERE calc_id = ? ORDER BY id DESC LIMIT 1", (cid,)).fetchone()
        proven = _proven(conn, cid)
    if last and last[0] and "BALER_CALC_FAST_CALL_S" in last[0] and proven:
        return (LIVE_CALL_S, "BALER_CALC_CALL_S")
    return (SUSPECT_CALL_S, "BALER_CALC_SUSPECT_CALL_S")


def _lane(conn, cid: int, cost: str | None) -> str:
    """fast, slow or suspect. suspect: its last run hit a worker call's limit (SUSPECT_CALL_S). slow: any of
    its last ten ordinary runs took longer than SHARE_S, or, before it has had one, the test run at save said a
    refresh would. Catching up (a backfill) doesn't count: in the fast lane it is cut at SHARE_S a pass and
    carries on the next."""
    last = conn.execute("SELECT error FROM calc_runs WHERE calc_id = ? ORDER BY id DESC LIMIT 1", (cid,)).fetchone()
    if last and last[0] and OVER_LIMIT in last[0]:
        return "suspect"
    worst = conn.execute("SELECT max(seconds) FROM (SELECT seconds FROM calc_runs WHERE calc_id = ? AND catchup = 0 "
                         "ORDER BY id DESC LIMIT 10)", (cid,)).fetchone()[0]
    if worst is None and cost:
        worst = json.loads(cost).get("seconds")
    return "slow" if worst is not None and worst > SHARE_S else "fast"


def pass_order(order: list[tuple[int, dict]], key: dict) -> list[tuple[int, dict]]:
    """The pass's order: by `key` (smallest first), but never a calc before a calc it reads that runs this pass.
    Calcs left behind carry the time they last ran in their key, so a backlog takes turns: before (Dec 23) ties
    went by dependency rank, and with ~100 calcs catching up the last ones, new calcs among them, were cut
    every pass and never ran."""
    defs = dict(order)
    deps = {cid: set(calcs._deps(d)) & defs.keys() - {cid} for cid, d in order}
    waiting = {cid: len(ds) for cid, ds in deps.items()}
    readers: dict[int, list[int]] = {}
    for cid, ds in deps.items():
        for dep in ds:
            readers.setdefault(dep, []).append(cid)
    ready = [(key[cid], cid) for cid, n in waiting.items() if n == 0]
    heapq.heapify(ready)
    out = []
    while ready:
        _k, cid = heapq.heappop(ready)
        out.append((cid, defs[cid]))
        for r in readers.get(cid, ()):
            waiting[r] -= 1
            if waiting[r] == 0:
                heapq.heappush(ready, (key[r], r))
    if len(out) < len(order):  # a cycle (refused at save): the rest in their key order, as before
        seen = {c for c, _d in out}
        out += sorted(((c, d) for c, d in order if c not in seen), key=lambda x: key[x[0]])
    return out


def tick(app, now_ms: int | None = None, only: int | None = None, lane: str | None = None,
         budget_s: float | None = None, skip: bool | None = None) -> list[dict]:
    """One pass over the enabled calcs, in dependency order; health recorded per calc.
    - `lane`: "fast" runs the calcs whose runs fit SHARE_S, "slow" the others (each lane is its own thread, so
      an expensive calc never holds up the cheap ones, and rules never wait on either); None: every calc.
    - in a lane, a calc runs when its refresh is due (refresh_s), or at once if a pass left it behind;
      without one (a direct call), every calc runs;
    - `budget_s`: past it, no calc starts, and the one running stops between worker calls; those left are run
      first next pass (their place kept). The fast lane runs with PASS_S, each calc with at most SHARE_S;
    - `skip`: calcs with nothing to do are not run (calc_due), each still run in full once an hour to check that;
      None: in a lane, as BALER_CALC_SKIP says (off by default; 1 turns it on); a direct call runs every calc."""
    out = []
    t_pass = time.time()
    now_s = (now_ms or int(t_pass * 1000)) / 1000
    order = _order(app)
    with app.pool.connection() as conn:
        calc_unchecked.sweep(conn)  # rows of a calc switched off or gone, or of a version no longer live
        state = {cid: (last, behind, cost) for cid, last, behind, cost in
                 conn.execute("SELECT id, last_run_at, behind, cost FROM calcs")}
        lanes = {cid: _lane(conn, cid, state[cid][2]) for cid, _d in order} if lane else {}
    rank = {cid: i for i, (cid, _d) in enumerate(order)}
    proven = {}
    if lane == "suspect":  # a calc with finished runs behind it goes ahead of one that has never finished
        with app.pool.connection() as conn:
            proven = {cid: _proven(conn, cid) for cid, _d in order if lanes.get(cid) == "suspect"}
    # left behind last pass: first now, the longest-waiting first; suspects after every healthy calc
    order = pass_order(order, {cid: (lanes.get(cid) == "suspect", not proven.get(cid, True), not state[cid][1],
                                     (state[cid][0] or 0) if state[cid][1] else 0, rank[cid]) for cid, _d in order})

    def mine(cid):
        if lanes[cid] == "suspect" and not SUSPECT_WORKER:
            return lane == "slow"
        return lanes[cid] == lane

    def due(cid, d):
        last, behind, _cost = state[cid]
        return not ((only is not None and cid != only) or (lane and not mine(cid))
                    or (lane and not behind and last is not None and now_s - last < refresh_s(d) - 1))

    order = [(cid, d) for cid, d in order if due(cid, d)]
    skipping = calc_due.SKIP if skip is None and lane else bool(skip)
    before: dict = {}
    checking: set = set()
    if skipping and only is None:
        memo = calc_due._memo(app)
        verified = memo.setdefault("verified", {})
        order, idle, before = calc_due.check(app, order, now_s)
        for cid, d in idle:  # the safety net: a calc judged not due, run in full once an hour (spread by id)
            if calc_due.verify_due(cid, now_s, verified.get(cid)):
                checking.add(cid)
                order.append((cid, d))
            verified.setdefault(cid, now_s)
        memo["stats"][lane or "all"] = {"at": now_s, "due": len(order) - len(checking), "skipped": len(idle) - len(checking),
                                        "checked": len(checking), "check_s": memo["stats"].get("check_s")}
    pre = None
    if _UNBATCHED.pop(lane, False):  # the last batch hit its limit: alone this pass, so the rule that hangs is
        pass                         # found (a suspect) instead of holding the batch, and the lane, every pass
    elif sum(d["shape"] == "periods" for _c, d in order) > 1:  # the rules' live minute, in one worker
        from baler.single import calc_periods

        if lane == "fast":
            _CALL.limit = (FAST_CALL_S, "BALER_CALC_FAST_CALL_S")
        try:
            pre = calc_periods.prepare(app, [(c, d) for c, d in order if d["shape"] == "periods"], now_ms)
        except Exception:  # noqa: BLE001 - each calc then runs alone, and records its own failure
            pre = None
        finally:
            _CALL.limit = None
        if pre and any(OVER_LIMIT in str(r.get("error") or "") or "TimeoutError" in str(r.get("error") or "")
                       for r, _top in pre.values()):
            # each alone now, with the pass's budget anew (the batch spent it), and not batched next pass either
            _UNBATCHED[lane] = True
            pre, t_pass = None, time.time()
    for cid, d in order:
        t0 = time.time()
        why = calcs.untrusted(d)
        if why:  # saved before the never-sum check, adding up what doesn't add: not run; what it stored stays,
            out.append({"id": cid, "targets": 0, "rows": 0, "skipped": [], "errors": [], "behind": False,  # marked
                        "catchup": False, "not_trusted": why, "error": None, "seconds": 0.0})
            continue
        if budget_s is not None and t0 - t_pass > budget_s:
            if cid in checking:  # a check that doesn't fit waits for a pass with room (verify_due stays true)
                continue
            with app.pool.connection() as conn:
                conn.execute("UPDATE calcs SET behind = 1 WHERE id = ?", (cid,))
            out.append({"id": cid, "deferred": True})
            continue
        deadline = None if budget_s is None else min(t_pass + budget_s, t0 + (SHARE_S if lane == "fast" else budget_s))
        if lane == "slow" and deadline is None:  # a long catch-up carries on next pass, after the others' turn
            deadline = t0 + SLOW_SHARE_S
        suspect = lanes.get(cid) == "suspect"
        if suspect:
            _CALL.limit = _suspect_limit(app, cid)
        elif lane == "fast":
            _CALL.limit = (FAST_CALL_S, "BALER_CALC_FAST_CALL_S")
        if cid in checking:  # the safety net: not a run (no calc_runs row, no failure counted, no lane change)
            try:
                r = verify_skip(app, cid, d, now_ms)
            except Exception as exc:  # noqa: BLE001 - a check that can't finish: the calc is due, nothing else
                r = {"due": True, "error": f"{type(exc).__name__}: {exc}", "differences": []}
            finally:
                _CALL.limit = None
            calc_due._memo(app)["verified"][cid] = now_s
            if r.get("due") or r.get("errors") or r.get("error"):
                calc_due.forget(app, cid)
            elif r.get("differences"):
                with app.pool.connection() as conn:
                    version = conn.execute("SELECT version FROM calcs WHERE id = ?", (cid,)).fetchone()
                calc_due.record_error(app, cid, version[0] if version else None,
                                      "judged not due, but values computed again from scratch differ from what "
                                      f"is stored (repaired): {json.dumps(r['differences'])[:1500]}")
                calc_due.forget(app, cid)
            out.append({"id": cid, "check": True, "seconds": round(time.time() - t0, 3),
                        **{k: r.get(k) for k in ("compared", "differences", "due", "errors", "error")}})
            continue
        try:
            r = run_calc(app, cid, d, now_ms, deadline, pre)
            err = "; ".join(f"{e['target']}: {e['error']}" for e in r["errors"]) or None
        except Exception as exc:  # noqa: BLE001 - one calc's failure doesn't stop the others; it's recorded
            r = {"targets": 0, "rows": 0, "skipped": [], "errors": [str(exc)], "behind": False, "catchup": False}
            err = f"{type(exc).__name__}: {exc}"
        finally:
            _CALL.limit = None
        secs = round(time.time() - t0, 3)
        # a first limit hit in a lane makes it a suspect (_lane), not failed: tried once more, after every healthy
        # calc, with the short limit. A suspect over it again, a memory limit or a direct call: failed at once
        demoted = lane in ("fast", "slow") and not suspect and bool(err) and OVER_LIMIT in err and f"{OVER_LIMIT} of memory" not in err
        if demoted:
            r = {**r, "behind": True, "catchup": False}
        with app.pool.connection() as conn:
            conn.execute("INSERT INTO calc_runs (calc_id, version, started_at, seconds, targets, rows, ok, error, catchup) "
                         "VALUES (?, (SELECT version FROM calcs WHERE id = ?), ?, ?, ?, ?, ?, ?, ?)",
                         (cid, cid, t0, secs, r["targets"], r["rows"], 0 if err else 1, err, int(r["catchup"])))
            conn.execute("UPDATE calcs SET last_run_at = ?, behind = ? WHERE id = ?", (now_s, int(r["behind"]), cid))
            # the targets this run could not check (calc_unchecked, #404), beside last_error: "*" when it failed as
            # a whole, which is every target. A run that reached every target clears the ones it checked; a rule
            # judged a point at a time has settled its own points, span by span (calc_periods.run)
            bad = {(e["target"] if isinstance(e, dict) else calc_unchecked.ALL):
                   (e["error"] if isinstance(e, dict) else e) for e in r["errors"]}
            version = conn.execute("SELECT version FROM calcs WHERE id = ?", (cid,)).fetchone()
            if version is not None and not demoted:
                done = not r["behind"]
                calc_unchecked.settle(conn, cid, version[0], bad, None if done and d["shape"] != "periods" else ())
                # the "*" row goes only after a run that judged its newest moment and found none of its targets
                # unchecked there: not one whose newest step raised for all (calc_periods.run wrote the row), nor a
                # periods pass with nothing new to judge (it judged no newest moment) (#403 integrate, delta review)
                if done and not bad and not r.get("whole_unchecked") and not (
                        d["shape"] == "periods" and r.get("idle")):
                    calc_unchecked.settle(conn, cid, version[0], {}, (calc_unchecked.ALL,))
            if demoted:
                err = None
            elif err:
                n = conn.execute("UPDATE calcs SET failures = failures + 1, last_error = ? WHERE id = ? RETURNING failures",
                                 (err, cid)).fetchone()[0]
                if n >= MAX_FAILURES or OVER_LIMIT in err:  # a limit hit fails it at once: it would only hit it again
                    conn.execute("UPDATE calcs SET enabled = 0 WHERE id = ?", (cid,))
                    from baler.single.calcs import audit_calc

                    audit_calc(conn, cid, "switched-off", "the engine", {"failures_in_a_row": n},
                               before={"enabled": True}, after={"enabled": False}, reason=err[:500])
            else:
                conn.execute("UPDATE calcs SET failures = 0, last_error = NULL WHERE id = ?", (cid,))
        if d["shape"] == "periods":  # its run history (unit_health): what a fix's clear days are judged by
            from baler.single import unit_health

            unit_health.record_calc_run(app, cid, d, now_s, err, bool(r["behind"]), since=t0)
        if skipping:
            calc_due.ran(app, cid, d, {**r, "error": err}, now_s, before.get(cid))
        out.append({"id": cid, **r, "error": err, "seconds": secs})
        if lane == "suspect":  # one a pass: the queue is ordered again before the next, so a proven calc that
            break              # becomes a suspect waits for at most the one call in flight
    if budget_s is not None:  # did the pass fit? while the last few didn't, the page says the node is full
        from baler.single import calc_status

        deferred = sum(1 for x in out if x.get("deferred"))
        calc_status.record_pass(app, lane or "all", budget_s, round(time.time() - t_pass, 3), len(out) - deferred,
                                deferred)
    if lane is None:  # pending versions: in their own thread (app.start_background), or here for a direct call
        from baler.single import calc_versions

        left = None if budget_s is None else t_pass + budget_s
        try:  # what each staging did is on its version (calc_versions.progress), not in this list of calcs
            calc_versions.stage_tick(app, now_ms, left, only)
        except Exception:  # noqa: BLE001,S110 - staging never stops the live calcs; a version records its own errors
            pass
    _prune(app)
    return out


def lag(app, cid: int, d: dict, tz: str = "UTC") -> dict:
    """How far the calc's outputs trail its inputs, worst target: {"ms", "says"} ("12 minutes behind", or
    "up to date", with when it next refreshes, in `tz`)."""
    from baler.single.calc_status import when

    with app.pool.connection() as conn:
        spans = dict(conn.execute("SELECT target, end_ts FROM calc_spans WHERE calc_id = ?", (cid,)).fetchall())
        last, behind = conn.execute("SELECT last_run_at, behind FROM calcs WHERE id = ?", (cid,)).fetchone()
    if d["shape"] == "periods":
        if "*" not in spans:
            return {"ms": None, "missing": 1, "says": "not judged yet"}
        ms = max(0, int((time.time() - spans["*"]) * 1000) - (0 if behind else 60_000))  # a pass a minute
        return {"ms": ms, "missing": 0, "says": f"judged to {when(spans['*'], tz)}"
                + (", behind" if behind else "")}
    worst, missing = 0, 0
    try:
        rows = [r for r in calcs.bind(app, d, cid)["bound"] if not r["problems"]]
    except calcs.CalcError:
        rows = []
    with app.pool.connection() as conn:
        for row in rows:
            pts = calcs.points_of(row)
            newest = conn.execute(f"SELECT max(last_ts) FROM points WHERE uri IN ({','.join('?' * len(pts))})",
                                  pts).fetchone()[0]
            if newest is None:
                continue
            if row["target"] not in spans:
                missing += 1
                continue
            end = int(newest) + 1
            if calc_due.partial_day(d):  # its span stops at the day in progress, which it leaves out on purpose
                end = _floor(end, d, _site_tz(app, row["target"], row))
            worst = max(worst, end - int(spans[row["target"]] * 1000))
    every = refresh_s(d)
    if missing and missing == len(rows):
        says = "not computed yet"
    elif missing:
        says = f"not computed yet for {missing} of {len(rows)} targets"
    elif worst > 120_000 and every <= 60 and not behind and last and time.time() - last < 120:
        # data time, not wall time: a reading (15 minutes of data, say) arrived since a pass that ran on time, and
        # the next pass computes it. QA4: this read "15 minutes behind" for the seconds before that pass
        says = f"its newest {_dur(worst - worst % 60_000)} of readings arrived since the last pass: computed on the next"
    elif worst > max(every, 60) * 1000 + 60_000 or behind:
        says = f"{_dur(worst - worst % 60_000) if worst >= 60_000 else 'under a minute'} behind its inputs"
    else:
        says = "up to date"
    says += f"; refreshes every {_dur(every * 1000)}"
    if last:
        says += f", last at {when(last, tz)}"
    return {"ms": worst, "missing": missing, "says": says}


def test_cost(app, cid: int, d: dict) -> dict | None:
    """A test run at save for a calc that recomputes all it has (whole history, or a running total from the
    start): one target's whole history, timed, and what a refresh of every target would cost. None when
    nothing has data yet."""
    reach = reach_of(d)
    if not (reach.get("whole") or reach["unbounded"]):
        return None
    rows = [r for r in calcs.bind(app, d, cid)["bound"] if not r["problems"]]
    if not rows:
        return None
    row = rows[0]
    pts = calcs.points_of(row)
    with app.pool.connection() as conn:
        ends = conn.execute(f"SELECT min(first_ts), max(last_ts) FROM points WHERE uri IN ({','.join('?' * len(pts))})",
                            pts).fetchone()
    if ends[0] is None:
        return None
    tz = _site_tz(app, row["target"])
    a, b = _floor(int(ends[0]), d, tz), int(ends[1]) + 1
    t0 = time.time()
    _CALL.limit = (STAGE_CALL_S, "BALER_CALC_STAGE_CALL_S")  # a save waits on it: never the live limit
    try:
        got = compute_many(app, d, [_job(app, d, row, tz, a, b, start_ms=a)])[0]
    finally:
        _CALL.limit = None
    one = time.time() - t0
    if "error" in got:
        return {"error": got["error"]}
    n = len(got["t"])
    total = round(one * len(rows), 2)
    every = refresh_s(d)
    what = "on every refresh" if reach.get("whole") else "after a late reading at its start"
    out = {"values": n, "targets": len(rows), "seconds": total, "refresh_s": every,
           "says": f"recomputes {n:,} values for each of {len(rows)} targets {what}, about {total:g} s "
                   f"(refreshes every {_dur(every * 1000)})"}
    if total > WARN_S:
        out["warning"] = (f"a refresh takes about {total:g} s: it runs in the slow lane, apart from the other calcs "
                          "and rules. Declare a reach to narrow it, or a longer refresh")
    with app.pool.connection() as conn:
        conn.execute("UPDATE calcs SET cost = ? WHERE id = ?", (json.dumps(out), cid))
    return out


DRY_CALL_S = float(os.environ.get("BALER_CALC_DRY_CALL_S", "10"))  # a save waits on its sample run
DRY_SPAN_S = {"series": 86_400, "periods": 6 * 3600}


def _utc(t_s: float) -> str:
    return datetime.fromtimestamp(t_s, timezone.utc).strftime("%Y-%m-%d %H:%M UTC")


def place_of(d: dict) -> str:
    """Where a calc's code runs (code_places): a rule's form, or a computed point's."""
    if d.get("shape") == "periods":
        return "rule_window" if d.get("form") == "window" else "rule_frame"
    return "series"


def own_names(d: dict) -> dict:
    """A calc's own names, as its code sees them: its inputs (not a rule's) and its parameters."""
    return {"inputs": [] if d.get("shape") == "periods" else list(d.get("inputs") or {}),
            "parameters": list(d.get("params") or {})}


def _refused(cid, target: str, a_s: float, b_s: float, error: str, app=None, d: dict | None = None):
    """A refusal that says what was tried, so a person can tell their code from a dead sensor: in the form's words
    (#503: the target's name, a name error's names; Save anyway, the form's button, never a request field)."""
    import openhay as oh

    from baler import haystack_api as ha
    from baler.single import code_places

    if d is not None:
        error = code_places.name_error(place_of(d), error, own_names(d))
    dis = target
    if app is not None:
        try:
            rec = app.backend.read_ids([oh.Ref(ha.uri_to_ref(target))])[0]
            dis = (rec or {}).get("dis") or target
        except Exception:  # noqa: BLE001 - its id says which it was
            dis = target
    tried = {"target": target, "dis": dis, "start": _utc(a_s), "end": _utc(b_s), "error": error,
             "explain": (f"/calcs/{cid}/explain?target={ha.uri_to_ref(target)}&at={int(b_s * 1000) - 1}" if cid
                         else None)}
    tried["page"] = "#calcs/explain?calc=" + tried["explain"][len("/calcs/"):].replace("/explain?", "&") \
        if tried["explain"] else None  # the same Explain, as a link on the page
    return calcs.SampleFailed(f"tried on {dis}, {tried['start']} to {tried['end']}: {error}. If the code is right "
                              "and the data is wrong, press Save anyway and give a reason: it waits to be accepted, "
                              "as any version", tried)


def dry_run(app, d: dict, cid: int | None = None) -> dict | None:
    """QA A8: before a version is saved, the expression over a small sample, with a short limit (DRY_CALL_S): one
    target with data for every input, its last day up to its newest reading (inputs held forward; a rule: its point with
    the newest reading, from up to 6 hours before). calcs.SampleFailed when it fails, or every step of a rule
    that had data fails, or it does not finish, saying the target, the span and the error. What was tried, else;
    None when no target has data for all its inputs (nothing to try it on)."""
    span = DRY_SPAN_S["periods" if d["shape"] == "periods" else "series"]
    _CALL.limit = (DRY_CALL_S, "BALER_CALC_DRY_CALL_S")
    try:
        if d["shape"] == "periods":
            from baler.single import alarms, calc_periods

            uris = calc_periods.points(app, d)
            if not uris:
                return None
            with app.pool.connection() as conn:
                row = conn.execute(f"SELECT uri, last_ts, first_ts FROM points WHERE uri IN ({','.join('?' * len(uris))}) "
                                   "AND last_ts IS NOT NULL ORDER BY last_ts DESC LIMIT 1", uris).fetchone()
            if row is None:
                return None
            b = row[1] / 1000 + 1
            a = max(b - span, row[2] / 1000)  # from its first reading: each step has data to judge
            t0 = time.time()
            res = alarms.replay(app, calc_periods.rule_of(cid or 0, d), a, b, step_s=calc_periods.step_of(d),
                                only=[row[0]], params=calc_periods.defaults(d), wall_s=DRY_CALL_S)
            if not res.get("ok"):
                raise _refused(cid, row[0], a, b, over_limit(res) or str(res.get("error")), app, d)
            absent = sum(int(x[4]) for x in res.get("not_judged") or [] if x[0] == "absent" and len(x) > 4)
            judged = (res.get("steps") or 0) - absent  # steps with a reading in reach
            if res.get("errors") and res["errors"] >= judged:
                raise _refused(cid, row[0], a, b, f"every one of its {res['errors']} steps with data failed: "
                                                  f"{res.get('first_error')}", app, d)
            return {"target": row[0], "start": _utc(a), "end": _utc(b), "steps": res.get("steps"),
                    "errors": res.get("errors"), "seconds": round(time.time() - t0, 3)}
        best = None  # of the targets whose inputs all have data, the one with the newest reading
        with app.pool.connection() as conn:
            for r in [r for r in calcs.bind(app, d, cid)["bound"] if not r["problems"]][:500]:
                pts = calcs.points_of(r)
                if not pts:
                    continue
                lasts = [x[0] for x in conn.execute(f"SELECT last_ts FROM points WHERE uri IN ({','.join('?' * len(pts))})",
                                                    pts).fetchall()]
                if len(lasts) < len(set(pts)) or any(x is None for x in lasts):
                    continue  # an input with no data: not a fair trial
                if best is None or max(lasts) > best[1]:
                    best = (r, max(lasts))
        if best is None:
            return None
        r, end = best
        tz = _site_tz(app, r["target"])
        b = int(end) + 1
        a = _floor(b - span * 1000, d, tz)
        t0 = time.time()
        got = compute_many(app, d, [_job(app, d, r, tz, a, b)])[0]
        if "error" in got:
            raise _refused(cid, r["target"], a / 1000, b / 1000, got["error"], app, d)
        return {"target": r["target"], "start": _utc(a / 1000), "end": _utc(b / 1000), "values": len(got["t"]),
                "seconds": round(time.time() - t0, 3)}
    finally:
        _CALL.limit = None


TEST_CALL_S = float(os.environ.get("BALER_CALC_TEST_CALL_S", "60"))  # a rule's test over its period, at most


def _zone_of_points(app, uris: list[str]) -> str:
    """The zone a test's period is said in: its points' sites' when they share one, else the install's."""
    from baler.single import findings as fx
    from baler.single import ranges

    pm = fx._point_map(app)
    sites = sorted({s for s in ((pm.get(u) or (None, None))[1] for u in uris) if s})
    zones = {fx.site_tz(app, s) for s in sites[:200]}
    if len(zones) == 1:
        return zones.pop()
    return ranges.shared(zones) or fx.site_tz(app, None)


def rule_test(app, d: dict, cid: int | None, days: float) -> dict:
    """A rule-shaped (periods) calc over the chosen `days` up to now, on every point it reads, judged as the engine
    judges it (calc_periods._judge: its step, lookback, parameters and each site's overrides), stored nowhere; with
    what it judged by unit (rule_verdict: the same answer the Alarms rule test gives) and what it covered (#471,
    #503). Over its time limit (TEST_CALL_S) it is tried again on the last day only, and says so."""
    from baler.single import alarms, calc_params, calc_periods, rule_verdict
    from baler.single.findings import local

    rule = calc_periods.rule_of(cid or 0, d)
    uris = calc_periods.points(app, d)
    pv = calc_params.values(app, cid, d) if cid else {}
    step = calc_periods.step_of(d)
    end = time.time()
    tz = _zone_of_points(app, uris)
    asked = days
    t0 = time.time()
    _CALL.limit = (TEST_CALL_S, "BALER_CALC_TEST_CALL_S")
    try:
        while True:
            start = end - days * 86400
            res = calc_periods._judge(app, rule, start, end, step, calc_periods._groups(d, uris, pv), uris,
                                      partial=True)
            # _judge has already put a time limit in words (over_limit's "went over its limit"): either is one
            stopped = not res.get("ok") and (over_limit(res) or OVER_LIMIT in str(res.get("error") or ""))
            if res.get("ok") or not stopped or days <= 1:
                break
            days = 1.0  # the chosen period is more than the test's limit: the last day, said so below
    finally:
        _CALL.limit = None
    if not res.get("ok") and stopped:  # the setting's name for the log; for a person, the test's time limit
        import logging

        logging.getLogger(__name__).warning("calc test over its limit: %s", over_limit(res) or res.get("error"))
        res = {**res, "error": f"stopped: it went over the test's time limit of {TEST_CALL_S:g} s"}
    cover = {"start": local(start, tz), "end": local(end, tz), "tz": tz, "days": days, "asked_days": asked,
             "units": None, "points": len(uris), "steps": int((end - start) // step), "step_min": step // 60,
             "seconds": round(time.time() - t0, 2)}
    if not res.get("ok"):
        from baler.single import code_places

        return {"ok": False, "shape": "periods", "covered": cover,
                "error": res["error"] if stopped else code_places.name_error(place_of(d), res.get("error"),
                                                                             own_names(d))}
    v = rule_verdict.verdict(app, rule, res, start, end)
    got, v = alarms.history_verdict(app, rule, res["intervals"], v, start, end)
    cover["units"] = v["units"]
    short = days < asked
    cover["says"] = (f"Covered {cover['start']} to {cover['end']} ({days:g} day{'' if days == 1 else 's'}), "
                     f"{v['units']} unit{'' if v['units'] == 1 else 's'} ({len(uris)} point"
                     f"{'' if len(uris) == 1 else 's'}), {cover['steps']:,} steps of {step // 60} min, in "
                     f"{cover['seconds']:g} s")
    if short:
        cover["short"] = (f"Only the last day: the {asked:g} days chosen went over the test's limit of "
                          f"{TEST_CALL_S:g} s. To see the rest, switch the rule on: its engine judges its "
                          "whole history in the background, a part at a time")
    return {"ok": True, "shape": "periods", "covered": cover, "verdict": v, "faults": got,
            "says": " · ".join([cover["says"], *v["says"]])}


def test_run(app, d: dict, cid: int | None = None, target: str | None = None, days: float = 1) -> dict:
    """POST /calcs/test: the expression over the last `days` (at most 7) of one target, stored nowhere. A series
    or KPI calc gives its values ({"t": [ms], "v": [...]}) for a preview chart, or the error in words; a rule (periods)
    gives what its sample run found (dry_run). The target: `target` (a ref or URI), else the one with the newest
    reading in all its inputs."""
    from baler import haystack_api as ha
    from baler.single.findings import local

    # a rule: up to 30 days, as the Alarms test (#503); a computed point's preview, a week
    days = max(1 / 24, min(float(calcs.TEST_DAYS.get(d["shape"], 7)), float(days)))
    bound = calcs.bind(app, d, cid)
    rows = [r for r in bound["bound"] if not r["problems"]]
    left_out = [{"target": r["target"], "dis": r.get("dis"), "why": r["problems"]} for r in bound["bound"] if r["problems"]]
    if d["shape"] == "periods":
        return {**rule_test(app, d, cid, days), "targets": bound["targets"]}
    if target:
        want = ha.ref_to_uri(target.lstrip("@")) if not target.startswith("urn:") else target
        rows = [r for r in rows if r["target"] == want]
        if not rows:
            raise calcs.CalcError(f"{target} is not one of the calc's targets (or is left out: see Left out)")
    best = None
    with app.pool.connection() as conn:
        for r in rows[:500]:
            pts = calcs.points_of(r)
            last = conn.execute(f"SELECT max(last_ts) FROM points WHERE uri IN ({','.join('?' * len(pts))})",
                                pts).fetchone()[0] if pts else None
            if last is not None and (best is None or last > best[1]):
                best = (r, last)
    if best is None:
        return {"ok": False, "targets": bound["targets"], "left_out": left_out[:50],
                "error": "no target has data in its inputs yet" if rows else "no target fits its Targets and Inputs: see Left out"}
    r, end = best
    unit, problem = output_unit(d, r)
    if problem:
        return {"ok": False, "target": ha.uri_to_ref(r["target"]), "dis": r.get("dis"), "error": problem}
    tz = _site_tz(app, r["target"], r)
    b = int(end) + 1
    a = _floor(b - int(days * 86_400_000), d, tz)
    _CALL.limit = (DRY_CALL_S, "BALER_CALC_DRY_CALL_S")
    t0 = time.time()
    try:
        got = compute_many(app, d, [_job(app, d, r, tz, a, b)])[0]
    finally:
        _CALL.limit = None
    out = {"target": ha.uri_to_ref(r["target"]), "dis": r.get("dis"), "unit": unit, "tz": tz, "start": local(a / 1000, tz),
           "end": local(b / 1000, tz), "targets": bound["targets"], "left_out": left_out[:50],
           "bound": {n: (x.get("point") or x.get("points")) for n, x in r["inputs"].items()},
           "seconds": round(time.time() - t0, 3)}
    if "error" in got:
        from baler.single import code_places

        if OVER_LIMIT in str(got["error"]) or str(got["error"]).startswith("TimeoutError"):  # the setting: the log's
            import logging

            logging.getLogger(__name__).warning("calc test over its limit: %s", got["error"])
            return {**out, "ok": False, "error": f"stopped: it went over the test's time limit of {DRY_CALL_S:g} s"}
        return {**out, "ok": False, "error": code_places.name_error(place_of(d), got["error"], own_names(d))}
    return {**out, "ok": True, "t": [int(x) for x in got["t"]], "v": [None if x is None or math.isnan(float(x)) else float(x) for x in got["v"]],
            "values": len(got["t"])}


def check_target(app, calc_id: int, target: str | None = None, auto: bool = False,
                 now_ms: int | None = None) -> dict:
    """Check reach: bring the calc up to date, recompute one target's whole history in one piece, and compare
    with what is stored. A difference means the incremental runs missed something (a declared reach too short,
    most likely): it is reported, recorded (calc_checks) and repaired with the full result. `target`: its URI,
    or None for the target checked longest ago."""
    from baler.single import history

    c = calcs.get(app, calc_id)
    if c is None:
        raise calcs.CalcError(f"no calc {calc_id}")
    d = c["definition"]
    rows = [r for r in calcs.bind(app, d, calc_id)["bound"] if not r["problems"]]
    if target:
        rows = [r for r in rows if r["target"] == target]
        if not rows:  # asked for one it doesn't compute: 404, and nothing run for it
            raise calcs.NotFound(f"no target {target} that calc {calc_id} computes")
    tick(app, now_ms=now_ms, only=calc_id)
    if not rows:
        return {"ok": False, "error": "no target it computes" + (f" is {target}" if target else "")}
    if not target:
        with app.pool.connection() as conn:
            last = dict(conn.execute("SELECT target, max(at) FROM calc_checks WHERE calc_id = ? GROUP BY target",
                                     (calc_id,)).fetchall())
        rows.sort(key=lambda r: (last.get(r["target"], 0), r["target"]))
    row = rows[0]
    tz = _site_tz(app, row["target"])
    with app.pool.connection() as conn:
        span = conn.execute("SELECT start_ts, end_ts FROM calc_spans WHERE calc_id = ? AND target = ?",
                            (calc_id, row["target"])).fetchone()
    out = {"ok": True, "calc": calc_id, "target": row["target"], "says": reach_of(d)["says"], "compared": 0,
           "differences": 0, "repaired": False}
    if span is not None:
        a, b = int(span[0] * 1000), int(span[1] * 1000)
        got = compute_many(app, d, [_job(app, d, row, tz, a, b, start_ms=a, now_ms=now_ms)])[0]
        if "error" in got:
            out.update(ok=False, error=got["error"])
        else:
            unit, _problem = output_unit(d, row)
            with app.pool.connection() as conn:
                ts, vals = history.read_arrays(conn, row["output"], a, b)
            stored = dict(zip((int(t) for t in ts), history._as_list(vals)))
            full = dict(zip(got["t"], got["v"]))
            diff = sorted(t for t in stored.keys() | full.keys() if stored.get(t) != full.get(t))
            out["compared"] = len(stored.keys() | full.keys())
            if diff:
                big = [abs(stored[t] - full[t]) for t in diff if t in stored and t in full]
                out.update(differences=len(diff), first=_iso(diff[0]), last=_iso(diff[-1]),
                           max_diff=max(big) if big else None, first_ms=diff[0], last_ms=diff[-1])
                with app.pool.connection() as conn:  # the full result is the right one
                    history.replace_point_range(conn, row["output"], a, b, got["t"], got["v"], unit)
                out["repaired"] = True
    with app.pool.connection() as conn:
        # only while the calc exists (one statement): a check that ends after the calc was deleted is not kept, nor
        # does it take an id ahead of the deleted calc's own checks, which a restore puts back (#426)
        conn.execute("INSERT INTO calc_checks (calc_id, target, at, auto, compared, differences, first_ms, last_ms, "
                     "max_diff, repaired, error) SELECT ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ? WHERE EXISTS "
                     "(SELECT 1 FROM calcs WHERE id = ?)",
                     (calc_id, row["target"], now_ms / 1000 if now_ms else time.time(), int(auto), out["compared"], out["differences"],
                      out.get("first_ms"), out.get("last_ms"), out.get("max_diff"), int(out["repaired"]), out.get("error"),
                      calc_id))
        if out["differences"]:
            conn.execute("UPDATE calcs SET last_error = ? WHERE id = ?",
                         ((f"reach check: {out['differences']} stored values differed from a full recompute of "
                           f"{row['dis']} ({out['first']} to {out['last']}); repaired. Its reach is too short."), calc_id))
    return out


NIGHTLY_HOUR_UTC = 3


def nightly(app, now_ms: int | None = None) -> dict | None:
    """Once a night (from NIGHTLY_HOUR_UTC, once in 20 hours), check one target of one calc: the calc checked
    longest ago (never first), one whose reach is on trust before one that isn't. None when it isn't due."""
    now = (now_ms or int(time.time() * 1000)) / 1000
    if datetime.fromtimestamp(now, timezone.utc).hour < NIGHTLY_HOUR_UTC:
        return None
    with app.pool.connection() as conn:
        last = conn.execute("SELECT max(at) FROM calc_checks WHERE auto = 1").fetchone()[0]
        if last is not None and now - last < 20 * 3600:
            return None
        cands = conn.execute("SELECT c.id, v.definition, (SELECT max(at) FROM calc_checks k WHERE k.calc_id = c.id) "
                             "FROM calcs c JOIN calc_versions v ON v.calc_id = c.id AND v.version = c.version "
                             "WHERE c.enabled = 1").fetchall()
    if not cands:
        return None
    cands.sort(key=lambda x: (x[2] or 0, not reach_of(json.loads(x[1]))["on_trust"], x[0]))  # a rotation
    return check_target(app, cands[0][0], auto=True, now_ms=now_ms)


def _prune(app) -> None:
    """dirty_log rows every enabled calc has read go."""
    with app.pool.connection() as conn:
        low = conn.execute("SELECT min(x) FROM (SELECT dirty_seen AS x FROM calcs WHERE enabled = 1 UNION ALL "
                           "SELECT dirty_seen FROM calc_stage WHERE kind = 'pending' AND state IN ('staging', 'ready'))"
                           ).fetchone()[0]
        if low is None:
            low = conn.execute("SELECT coalesce(max(id), 0) FROM dirty_log").fetchone()[0]
        # the newest row stays: its id is the floor of the next one (an empty table would number from 1 again,
        # under every calc's dirty_seen, and the next late write would be passed over: lost until Dec 23)
        conn.execute("DELETE FROM dirty_log WHERE id <= ? AND id < (SELECT max(id) FROM dirty_log)", (low,))


def inputs_of(app, cid: int, d: dict) -> dict[str, list[str]]:
    """The points each target reads ({"*": the rule's points} for a periods calc): what a retry marks."""
    if d["shape"] == "periods":
        from baler.single import calc_periods

        return {"*": calc_periods.points(app, d)}
    return {r["target"]: calcs.points_of(r) for r in calcs.bind(app, d, cid)["bound"] if not r["problems"]}


def judge_again(app, cid: int, why: str, span_id: int | None = None) -> dict:
    """calc_failed.retry for the live version: its spans not judged (or one), on the next pass."""
    c = calcs.get(app, cid)
    if c is None:
        raise calcs.CalcError(f"no calc {cid}")
    ins = inputs_of(app, cid, c["definition"])
    with app.pool.connection() as conn, conn.transaction():
        return calc_failed.retry(conn, cid, ins, why, span_id)
