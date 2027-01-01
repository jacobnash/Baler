"""Calculations (todo/calculations-design.md, revision 2): step 1, the model.

A calc is a saved definition with an output shape: `series` (a computed point's history), `periods`
(fault periods, as rules make) or `kpi` (one value per target per site-local day). This step holds the
definition and its versions, binds it (targets, then each target's inputs, with units checked and
converted), and refuses a dependency cycle. The engine that runs calcs is step 2.

    targets   a Haystack filter: one output per matching equip or site
    inputs    {name: spec}; a spec is a filter relative to the target (the target's point that matches,
              as rules' sib() does), "@ref" (one point for every target), or "calc:<id>" (that calc's
              output for the same target); or a dict {filter|ref|calc, unit}, where unit is the unit the
              expression wants that input in: a point in another unit of the same kind is converted,
              one of another kind (or with no unit) is refused for that target, with the reason
    params    {name: {type, unit, default, min, max, doc}}
    expr      one pandas expression, or lines of assignments ending in `result = ...`

Routes (a site-limited caller sees each calc's rows for its own sites only; viewers never see an expression or
its parameters):

    GET    /calcs                     every calc
    GET    /calcs/<n>                 one calc
    GET    /calcs/<n>/versions        its versions
    GET    /calcs/<n>/versions/<v>    one of them
    GET    /calcs/<n>/versions/<v>/code   admin, operator: the version as text (?against=<v2>: the lines that differ)
    GET    /calcs/<n>/removal         admin: what deleting it takes with it, and what still reads it
    GET    /calcs/<n>/diff            a pending version against the current one
    GET    /calcs/<n>/params          its parameters and overrides
    GET    /calcs/<n>/params/audit    who changed them, when and why
    GET    /calcs/<n>/explain         how one target's value was worked out (?target=, ?at=)
    GET    /calcs/<n>/quality         its fault periods' and values' quality (what was not judged, and why)
    GET    /calcs/<n>/audit           who changed what and when (no expression)
    GET    /calcs/<n>/runs            the last runs: when, how long, rows, and the error in words
    GET    /calcs/untracked           points a script wrote once: candidates to make calcs
    GET    /calcs/storage             what staging and kept values hold, all calcs
    GET    /calcs/capacity            is the node full: passes that ran out of time
    GET    /calcs/hints               each shape's example code for the form, and the names its code has
    GET    /calcs/deleted             operators and admins: deleted calcs
    GET    /calcs/audit               operators and admins: every calc's change trail (?calc=<n>: one)
    POST   /calcs                     admin with the code grant: a new calc, or a new version of one ({id, ...})
    POST   /calcs/bind                what a definition would apply to (targets, inputs); nothing stored
    POST   /calcs/mixed/acknowledge   admin: a mixed point ({point, reason}) looked at; it stays in no total
    POST   /calcs/mixed/decide        admin: a point written under two names ({point, series: one|two, reason})
    POST   /calcs/test                the expression over a few days of one target; stored nowhere
    POST   /calcs/<n>/check           admin: check reach, one target in full {target}
    POST   /calcs/<n>/params          admin: an override {param, scope, ref, value, reason}, or {..., clear: true}
    POST   /calcs/<n>/judge-again     admin: spans not judged ({span} or all), judged again on the next pass
    POST   /calcs/<n>/switch          admin: {on: true|false, reason}
    POST   /calcs/<n>/versions/<v>/accept     admin with the code grant: a pending version becomes current
           (one with steps not judged only with override and a reason)
    POST   /calcs/<n>/versions/<v>/reject     admin: a pending version dropped
    POST   /calcs/<n>/versions/<v>/rollback   admin with the code grant: an old version, recomputed as a new
           pending one
    POST   /calcs/deleted/<n>/restore admin with the code grant: a deleted calc back
    DELETE /calcs/<n>                 admin: delete it (restorable from /calcs/deleted)
"""

from __future__ import annotations

import ast
import json
import math
import re
import threading
import time
import weakref
from datetime import datetime, timezone

from baler import hisquery as _hq  # record ids into filters: _hq.ref
from baler.single import kpi_rollup, site_settings, units

SHAPES = ("series", "periods", "kpi")
FOLDS = ("mean", "sum", "max", "min", "last", "expr")
INTERVALS = {"1min": 60, "5min": 300, "15min": 900, "30min": 1800, "1h": 3600, "1day": 86400}
PARAM_TYPES = ("number", "bool", "text", "duration")
ROLLUPS = kpi_rollup.ROLLUPS
PARTIAL = ("exclude", "include", "prorate")
NAME = re.compile(r"^[a-z_][A-Za-z0-9_]*$")
# names an expression may not take for an input or parameter: they mean something already
RESERVED = {"result", "his", "points", "pd", "np", "math", "params", "sib", "site_oat", "occupied", "local_hour",
            "held", "stale", "silent", "reversals", "changes", "covered", "fn", "rise_days"}


LAG_S = 60  # a periods calc judges a moment this long after it: readings stamped just before it have come in


class CalcError(ValueError):
    pass


class NotFound(CalcError):
    """What the request names isn't there (a calc, a version, a target, a span, a period): 404."""


# QA A5: a number past this is no sensible id, count, time, setting or parameter (1e308 and 2**64 were 500s)
MAX_NUMBER = 1e15
TEXT_LIMITS = {"name": 200, "description": 2000, "targets": 2000, "expr": 20000, "note": 500, "unit": 50,
               "doc": 2000, "filter": 2000, "rule_id": 200, "pack_rule": 200, "target": 2000}


def number_ok(v, lo: float = -MAX_NUMBER, hi: float = MAX_NUMBER) -> bool:
    """A JSON number (not a boolean), finite, within lo..hi."""
    # the range first: an integer of hundreds of digits compares exactly, where isfinite() raises OverflowError
    return isinstance(v, (int, float)) and not isinstance(v, bool) and lo <= v <= hi and math.isfinite(v)


# The most days a Test runs over, by shape: POST /calcs/test takes these, and the form offers what GET /calcs/hints
# gives from here (a rule, 30 days as the Alarms test; a computed point's or KPI's preview, a week) (#503)
TEST_DAYS = {"series": 7, "kpi": 7, "periods": 30}


# A field's name as the Calculations form labels it: what an error says, so it names something on the form (#503)
LABELS = {"name": "Name", "description": "Description", "shape": "Shape", "targets": "Targets", "expr": "Expression",
          "inputs": "Inputs", "params": "Parameters (JSON)", "interval": "Interval", "fold": "Fold", "unit": "Unit",
          "precision": "Decimals", "note": "Note", "reason": "Reason", "pick": "Which points it takes (pick)",
          "severity": "Severity", "form": "The rule's form (form)", "quality": "Quality (quality)",
          "kpi": "The KPI's settings (kpi)"}


def text_field(req: dict, key: str, required: bool = False, what: str | None = None, strip: bool = True) -> str:
    """Field `key` of `req` as text, stripped ("" when left out or null); CalcError, in plain words, for anything
    else (an object, a number) or text past its limit (TEXT_LIMITS). `strip` False: as given (a field a stored
    definition has always kept as given, so saving it again is still no new version)."""
    v = req.get(key)
    limit = TEXT_LIMITS.get(key, 500)
    if v is None:
        v = ""
    if not isinstance(v, str) or len(v.strip() if strip else v) > limit:  # measured as kept (as require_reason)
        raise CalcError(f"{what or LABELS.get(key, key)} is text, up to {limit} characters")
    if required and not v.strip():
        raise CalcError(f"{what or LABELS.get(key, key)} is needed")
    return v.strip() if strip else v


def flag(req: dict, key: str) -> bool:
    """A true/false field: true or false, or left out (false); anything else ("yes", 1) is a CalcError."""
    v = req.get(key)
    if v is not None and not isinstance(v, bool):
        raise CalcError(f"{key} is true or false (or leave it out)")
    return v is True


def choice(req: dict, key: str, among, default=None):
    """An optional field that is one of `among`: left out (null or "") it is `default`; anything else (false, an
    object) is a CalcError listing what it takes."""
    v = req.get(key)
    if v is None or v == "":
        return default
    if not isinstance(v, str) or v not in among:
        raise CalcError(f"{LABELS.get(key, key)} is one of {', '.join(among)}")
    return v


def mapping(req: dict, key: str, what: str) -> dict:
    """An optional object field: left out (null) it is {}; anything else ("", false, a list) is a CalcError."""
    v = req.get(key)
    if v is None:
        return {}
    if not isinstance(v, dict):
        raise CalcError(f"{LABELS.get(key, key)} is {what}")
    return v


def calc_id_field(req: dict, key: str = "id") -> int | None:
    """A calc's id in a body: a whole number or its digits; None when left out."""
    v = req.get(key)
    if v in (None, ""):
        return None
    n = v if isinstance(v, int) and not isinstance(v, bool) else _num(v) if isinstance(v, str) else None
    if n is None or not 0 <= n <= MAX_NUMBER:
        raise CalcError(f"{key} is a calc's number")
    return n


class SampleFailed(CalcError):
    """A8: the expression failed on its sample at save. `tried`: target, start, end, error, explain."""

    def __init__(self, msg: str, tried: dict):
        super().__init__(msg)
        self.tried = tried


class PendingConflict(CalcError):
    """A new version saved while another waits to be accepted (409): the request names it, and only
    `"replace": true` replaces it, so a second edit never silently throws away the first."""

    def __init__(self, msg: str, pending: int):
        super().__init__(msg)
        self.pending = pending


def pending_version(conn, cid: int):
    """(version, saved_by, saved_at, definition) of the calc's version waiting to be accepted, or None."""
    return conn.execute("SELECT s.version, v.saved_by, v.saved_at, v.definition FROM calc_stage s JOIN calc_versions v "
                        "ON v.calc_id = s.calc_id AND v.version = s.version WHERE s.calc_id = ? AND s.kind = 'pending' "
                        "AND s.state IN ('staging', 'ready') ORDER BY s.version DESC LIMIT 1", (cid,)).fetchone()


def check_pending(conn, cid: int, replace: bool, d: dict | None = None) -> dict | None:
    """Before a new pending version: PendingConflict if one waits and `replace` isn't set; the pending one's
    {id, version, state} when `d` is exactly its definition (saving it again is not a new version), and None
    when `d` is the current definition (no version at all: e.g. a moved rule only switched off)."""
    p = pending_version(conn, cid)
    if p is None:
        return None
    if d is not None and json.loads(p[3]) == d:
        return {"id": cid, "version": p[0], "state": "pending", "unchanged": True}
    if d is not None:
        cur = conn.execute("SELECT v.definition FROM calcs c JOIN calc_versions v ON v.calc_id = c.id AND "
                           "v.version = c.version WHERE c.id = ?", (cid,)).fetchone()
        if cur and json.loads(cur[0]) == d:
            return None
    if replace:
        return None
    at = time.strftime("%Y-%m-%d %H:%M UTC", time.gmtime(p[2] or 0))
    raise PendingConflict(f"version {p[0]} is waiting to be accepted (saved by {p[1]} at {at}): accept or reject it "
                          'first, or send "replace": true to replace it', p[0])


def output_uri(calc_id: int, target_uri: str) -> str:
    """The output point a calc writes for one target: fixed by the calc and the target, so another
    calc can name it (`calc:<id>`) before it exists."""
    return f"urn:point:calc/{calc_id}/{target_uri.split(':', 2)[-1]}"  # a URI: its ref escapes it


def written_by(uri: str) -> str | None:
    """Why `uri` can't be written by hand (a calc's output: the calc owns its history), or None."""
    m = re.match(r"^urn:point:calc/(\d+)/", uri)
    if not m:
        return None
    return (f"this point is calc {m.group(1)}'s output: its history is the calc's to write. Change the calc, "
            "or its inputs, and it recomputes")


def _input(name: str, spec) -> dict:
    if not NAME.match(name) or name in RESERVED:
        raise CalcError(f"input {name!r}: a name is letters, digits and _, starting with a letter, and not one of "
                        f"{', '.join(sorted(RESERVED))}")
    if isinstance(spec, str):
        spec = {"ref": spec[1:]} if spec.startswith("@") else {"calc": spec[5:]} if spec.startswith("calc:") else {"filter": spec}
    kinds = ("filter", "ref", "calc", "all", "energy")
    if isinstance(spec, dict):
        for k in (*kinds, "unit"):
            v = spec.get(k)
            if not (v is None or (isinstance(v, str) and len(v) <= TEXT_LIMITS["filter"])
                    or (k == "calc" and _int(v) and 0 <= v <= MAX_NUMBER)):
                raise CalcError(f"input {name!r}: {k} is text, up to {TEXT_LIMITS['filter']} characters")
    if not isinstance(spec, dict) or len([k for k in kinds if spec.get(k)]) != 1:
        raise CalcError(f"input {name!r}: give one of filter, @ref, calc:<id>, all (every matching point) or "
                        "energy: daily (the site's kWh per whole day, as the Energy page has it)")
    out = {k: str(spec[k]).strip() for k in kinds if spec.get(k)}
    if out.get("energy", "daily") != "daily":
        raise CalcError(f"input {name!r}: energy is daily (kWh per whole site-local day)")
    if "calc" in out and _num(out["calc"]) is None:
        raise CalcError(f"input {name!r}: calc:<id> takes a calc's number")
    if spec.get("unit"):
        out["unit"] = units.name(str(spec["unit"]))
    return out


def _param(name: str, d) -> dict:
    if not NAME.match(name) or name in RESERVED:
        raise CalcError(f"parameter {name!r}: a name is letters, digits and _, starting with a letter")
    if not isinstance(d, dict) or d.get("type", "number") not in PARAM_TYPES:
        raise CalcError(f"parameter {name!r}: type is one of {', '.join(PARAM_TYPES)}")
    t = d.get("type", "number")
    out = {"type": t, "doc": text_field(d, "doc", what=f"parameter {name!r}: doc", strip=False)}
    if text_field(d, "unit", what=f"parameter {name!r}: unit", strip=False):
        out["unit"] = units.name(d["unit"])
    for k in ("min", "max"):
        if d.get(k) is not None:
            if t != "number" or not number_ok(d[k]):
                raise CalcError(f"parameter {name!r}: {k} is for numbers (finite, at most {MAX_NUMBER:g} across)")
            out[k] = d[k]
    if "default" not in d:
        raise CalcError(f"parameter {name!r} needs a default")
    if d["default"] is None and text_field(d, "inherits", what=f"parameter {name!r}: inherits", strip=False):
        # no value of its own until an override sets one: what `inherits` names stands (a rule's validity
        # parameters: the site's validity setting)
        out.update(default=None, inherits=d["inherits"])
        return out
    out["default"] = check_value(name, out, d["default"])
    return out


def check_value(name: str, p: dict, v):
    """`v` as parameter `name` (declared as `p`) takes it, or CalcError saying why not."""
    t = p["type"]
    ok = {"number": isinstance(v, (int, float)) and not isinstance(v, bool), "bool": isinstance(v, bool),
          "text": isinstance(v, str), "duration": isinstance(v, (int, float)) and not isinstance(v, bool) and v >= 0}[t]
    if ok and t in ("number", "duration") and not number_ok(v):  # NaN, infinities, 1e308 (QA A5)
        ok = False
    if ok and t == "text" and len(v) > TEXT_LIMITS["doc"]:
        ok = False
    if not ok:
        shown = repr(v) if len(repr(v)) <= 60 else repr(v)[:57] + "..."
        raise CalcError(f"parameter {name!r} is a {t}" + (" (seconds, 0 or more)" if t == "duration" else
                                                          " (finite)" if t == "number" else
                                                          f" (up to {TEXT_LIMITS['doc']} characters)" if t == "text"
                                                          else "") + f", not {shown}")
    if t == "number" and (("min" in p and v < p["min"]) or ("max" in p and v > p["max"])):
        raise CalcError(f"parameter {name!r}: {v} is outside {p.get('min', '')}–{p.get('max', '')}")
    return v


def _int(v) -> bool:
    return isinstance(v, int) and not isinstance(v, bool)


# a narrowing of the targets the filter finds: "site meters", each site's meters as the Energy view counts them
# (energy.site_meters: its siteMeter, else its main meters)
PICKS = ("site meters",)


def parse(req: dict) -> dict:
    """A calc definition as POST /calcs reads it, checked; CalcError says what is wrong."""
    d = {"name": text_field(req, "name"), "description": text_field(req, "description"),
         "shape": choice(req, "shape", SHAPES, "series"), "targets": text_field(req, "targets"),
         "expr": text_field(req, "expr")}
    if not d["name"] or not d["targets"] or not d["expr"]:
        raise CalcError("a calc needs a Name, Targets (a filter) and an Expression"
                        + (" (Code)" if d["shape"] == "periods" else ""))
    text_field(req, "note")
    text_field(req, "reason")  # the reason to save over a failed sample
    for k in ("replace", "override"):
        flag(req, k)
    try:
        compile(d["expr"], "<calc>", "eval")
    except SyntaxError:  # not one expression: statements, which end by setting result
        try:
            compile(d["expr"], "<calc>", "exec")
        except SyntaxError as exc:
            raise CalcError(f"{'Code' if d['shape'] == 'periods' else 'Expression'}: SyntaxError: {exc.msg} "
                            f"(line {exc.lineno})") from None
        if d["shape"] != "periods" and not re.search(r"^result\s*=", d["expr"], re.MULTILINE):
            raise CalcError("an Expression of several lines ends by setting result = ...")
    ins = {} if req.get("inputs") is None else req["inputs"]
    if d["shape"] == "periods":  # a rule: targets are its points, its code reads them as `his` (calc_periods)
        if ins != {}:
            raise CalcError("a rule (periods) has no Inputs: its code reads the points its filter matches as his, "
                            "and another point of the same unit with sib('<filter>')")
    elif not isinstance(ins, dict) or not ins:
        raise CalcError("Inputs: at least one, a line each as name = filter")
    d["inputs"] = {k: _input(k, v) for k, v in ins.items()}
    ps = mapping(req, "params", 'a JSON object: {"name": {"type": "number", "default": 5}, ...}')
    d["params"] = {k: _param(k, v) for k, v in ps.items()}
    clash = set(d["inputs"]) & set(d["params"])
    if clash:
        raise CalcError(f"{', '.join(sorted(clash))}: both an input and a parameter (Inputs and Parameters): "
                        "rename one")
    try:
        iv = choice(req, "interval", INTERVALS, "1day" if d["shape"] == "kpi" else None)
    except CalcError:
        raise CalcError(f"Interval is one of {', '.join(INTERVALS)}, or as the inputs come") from None
    if d["shape"] == "kpi" and iv != "1day":
        raise CalcError("a KPI is one value per site-local day: Interval 1day")
    d["interval"] = iv
    raw = [k for k, v in d["inputs"].items() if "all" in v or "energy" in v]
    d["fold"] = choice(req, "fold", FOLDS, "expr" if raw else "mean")
    if raw and d["fold"] != "expr":  # a frame of points, or whole days: no one interval to fold them onto
        raise CalcError(f"{', '.join(raw)}: an all or energy input is given as it is: Fold expr, and the "
                        "Expression folds it")
    pick = choice(req, "pick", PICKS, None)
    if pick:  # kept out unless given: a calc saved before it is unchanged
        d["pick"] = pick
    d["unit"] = units.name(text_field(req, "unit", strip=False)) or None
    prec = req.get("precision")
    if prec is not None and (not isinstance(prec, int) or isinstance(prec, bool) or not 0 <= prec <= 6):
        raise CalcError("Decimals is 0 to 6 (leave it blank: the finest of the inputs')")
    d["precision"] = prec
    reach = req.get("reach")
    if reach not in (None, ""):
        ok = reach in ("day", "week", "month", "quarter", "year", "unbounded") or number_ok(reach, 0)
        if not ok:
            raise CalcError("How far after an input changes the output can differ (reach) is seconds (0 or more), "
                            "day, week, month, quarter, year or unbounded")
        d["reach"] = reach
    refresh = req.get("refresh")
    if refresh not in (None, ""):
        if not number_ok(refresh, 60, 366 * 86400):
            raise CalcError("How often the calc runs (refresh) is seconds, 60 to 31622400 (a year)")
        d["refresh"] = int(refresh)
    q = mapping(req, "quality", "{min_coverage, partial, mask_faulted, min_members}")
    if not isinstance(q.get("mask_faulted", True), bool):
        raise CalcError("Whether readings in a fault are left out (quality mask_faulted) is true or false")
    cov = q.get("min_coverage", 0.9)
    if not number_ok(cov, 0, 1) or not isinstance(q.get("partial", "exclude"), str) or q.get("partial", "exclude") not in PARTIAL:
        raise CalcError("The share of an interval its readings must cover (quality min_coverage) is 0 to 1, and what "
                        f"an interval short of it does (quality partial) is one of {', '.join(PARTIAL)}")
    d["quality"] = {"min_coverage": cov, "partial": q.get("partial", "exclude"), "mask_faulted": bool(q.get("mask_faulted", True))}
    if "min_members" in q:  # the share of an every-matching-point input's members that must report (default 0.9);
        mm = q["min_members"]  # kept out of the definition unless given, so a calc saved again unchanged stays one version
        if not number_ok(mm, 0, 1):
            raise CalcError("The share of its points that must report (quality min_members) is 0 to 1")
        d["quality"]["min_members"] = mm
    if d["shape"] == "periods":
        d["severity"] = choice(req, "severity", ("info", "warning", "critical"), "warning")
        d["form"] = choice(req, "form", ("frame", "window"), "frame")
        # left out: the default; sent as 0 or null: refused, never quietly the default (QA B2)
        look, step, hist = req.get("lookback_min", 60), req.get("step", 900), req.get("history_days", 30)
        cost = req.get("cost_per_hour")
        if d["form"] not in ("frame", "window") or not _int(look) or not 1 <= look <= 60 * 1440:
            raise CalcError("The rule's form (form) is frame or window, and how far back it looks (lookback_min) is 1 to "
                            "86400 minutes (60 days)")
        if not _int(step) or not 60 <= step <= 3600 or 86400 % step:
            raise CalcError("How often the rule is judged (step) is seconds, 60 to 3600, dividing a day")
        if not _int(hist) or not 0 <= hist <= 3660:
            raise CalcError("How far back a new rule looks the first time (history_days) is 0 to 3660 days")
        if cost not in (None, "") and not number_ok(cost, 0):
            raise CalcError(f"What an hour in fault costs (cost_per_hour) is a number, 0 to {MAX_NUMBER:g}")
        from baler.single.alarms import holds_past

        if d["form"] == "frame" and holds_past(d["expr"], look):
            raise CalcError(holds_past(d["expr"], look))
        d.update(lookback_min=look, step=step, history_days=hist,
                 cost_per_hour=None if cost in (None, "") else cost)
        lag = req.get("lag_s", LAG_S)
        if not isinstance(lag, int) or isinstance(lag, bool) or not 0 <= lag <= step:
            raise CalcError("How long after a moment it is judged, so readings stamped before it have arrived (lag_s), "
                            "is seconds, 0 to how often it is judged")
        if lag != LAG_S:  # the default is left out, so a definition saved before it existed is unchanged
            d["lag_s"] = lag
        for k in ("rule_id", "pack_rule"):  # a rule moved here: its stored periods keep the rule's id; its cost
            v = req.get(k)  # model (fault_cost), as the pack rule's
            if _int(v) and k == "rule_id" and 0 <= v <= MAX_NUMBER:
                v = str(v)
            elif v is not None and not isinstance(v, str):
                raise CalcError(f"{k} is text")
            if v:
                d[k] = text_field({k: v}, k)
    if d["shape"] == "kpi":
        k = mapping(req, "kpi", "{rollup, better, normalise, area_unit, dd_base, goal}")
        if not isinstance(k.get("rollup", "sum"), str) or k.get("rollup", "sum") not in ROLLUPS \
                or not isinstance(k.get("better", "lower"), str) or k.get("better", "lower") not in ("lower", "higher"):
            raise CalcError(f"Roll-up is one of {', '.join(ROLLUPS)}; Better is lower or higher")
        # not given: sum, except for a quantity that doesn't add (a %, a temperature, a pressure: no_sum below),
        # whose days and sites are averaged
        rollup = k.get("rollup", kpi_rollup.decide(None, d["unit"])[0])
        d["kpi"] = {"rollup": rollup, "better": k.get("better", "lower")}
        _kpi_view(d, k)
    no_sum(d, d["unit"])
    return d


# What may be added up, over time or over sites (review of fbe78e4, M3: default-deny). Only a quantity known to be
# extensive: energy (real, apparent, reactive), volume, mass, a count, time, money, or a change in temperature (Δ°F
# adds; °F doesn't). Anything else is refused a sum: an intensive quantity (a %, a temperature, a pressure, kW, an
# airflow, any rate or ratio), and a unit it doesn't know ("pct", "CFM") or no unit at all, since nothing says those
# add up. A sum over the points of one instant (sum(axis=1)) is not over time.
ADDITIVE = ("energy", "apparent energy", "reactive energy", "volume", "mass", "count", "time", "currency",
            "temperature differential")
COUNT_UNITS = {"count"}  # a count has no unit in the database: this spelling, and only it, says "count"
# kept for what reads it: the sections that are never added (a subset of what may_sum refuses)
NOT_ADDED = ("dimensionless", "temperature", "pressure", "volumetric flow", "mass flow",
             "power", "apparent power", "reactive power", "power per area", "power per volumetric flow",
             "cooling efficiency", "electric potential", "electric current", "electric current density",
             "electric field strength", "frequency", "velocity", "angular velocity", "acceleration",
             "heating rate", "illuminance", "luminance", "density", "specific enthalpy")


def may_sum(unit: str | None) -> str | None:
    """None when figures in `unit` may be added up (ADDITIVE); else why not, naming the unit. The one never-sum check:
    calcs (fold and roll-up), KPI views, and dashboard KPI and chart tiles all ask it."""
    if unit is None or unit == "":
        return ("its figures have no unit, so nothing says they add up: give the input a unit (e.g. kWh) to add it "
                "up, or the calc one that adds (kWh, m³, kg, count, h, $)")
    known = units.unit(unit) is not None or unit in COUNT_UNITS  # not the fallback: an unknown "energy" is unknown
    dim = units.dimension(unit) or ""
    if known and (dim.split(":", 1)[0] in ADDITIVE or dim == "degree days"):  # degree days add, as they always did
        return None
    if not known:
        return (f"{unit!r} isn't a unit known to add up (energy, volume, mass, a count, time or money), so its "
                "figures aren't added")
    if dim == "temperature":
        return (f"{unit} figures are absolute temperatures: 70 {unit} and 70 {unit} are not 140 {unit} (a change in "
                f"temperature, Δ{unit}, adds)")
    return f"{unit} figures don't add up ({dim}: 30 days at 60 % is not 1,800 %, four readings of 10 kW are not 40 kW)"


# What may be added up over the points of one instant (a frame's .sum(axis=1)): a quantity extensive across points.
# Two meters' kW add, two zones' °F don't. Over time, may_sum still decides.
ACROSS = ("power", "energy", "volumetric flow", "mass flow", "volume", "mass", "count", "currency")


def may_sum_across(unit: str | None) -> str | None:
    """None when one instant's points in `unit` may be added up (ACROSS); else why not, naming the unit."""
    if unit is None or unit == "":
        return ("its points have no unit, so nothing says they add up: give the input one that does (kW, kWh, "
                "gal/min, m³, kg, count, $)")
    known = units.unit(unit) is not None or unit in COUNT_UNITS
    if not known:
        return f"{unit!r} isn't a unit known to add up across points (power, energy, a flow, volume, mass, a count, money)"
    dim = (units.dimension(unit) or "").split(":", 1)[0]
    if dim in ACROSS:
        return None
    if dim == "temperature":
        return f"{unit} figures are absolute temperatures: two zones at 70 {unit} are not 140 {unit}"
    return f"{unit} figures don't add up across points ({dim}: two zones at 60 % are not 120 %)"


def not_added(unit: str | None) -> bool:
    """A quantity whose days and sites aren't added up (may_sum says why): averaged, never summed (acceptance run 2,
    "Zone comfort 4335.4 %")."""
    return may_sum(unit) is not None


_SUM_NAMES = {"sum", "nansum", "cumsum", "nancumsum", "einsum", "dot", "vdot", "inner", "tensordot", "matmul",
              "convolve", "correlate", "accumulate", "trapz", "trapezoid", "fsum"}


def _is_sum_name(node) -> bool:
    """A name that sums: _SUM_NAMES (dot and inner products, convolution, itertools' accumulate); np.add's reduce,
    reduceat and accumulate; functools' reduce."""
    if isinstance(node, ast.Attribute):
        if node.attr in _SUM_NAMES:
            return True
        return node.attr in ("reduce", "reduceat") and isinstance(node.value, ast.Attribute) \
            and node.value.attr == "add" or node.attr == "reduce" and isinstance(node.value, ast.Name) \
            and node.value.id == "functools"
    return isinstance(node, ast.Name) and (node.id in _SUM_NAMES or node.id == "reduce")


def _is_count(node) -> bool:
    """len(x), x.count(), x.size, x.shape[...]: a mean times one of these is a sum."""
    if isinstance(node, ast.Subscript):
        node = node.value
    if isinstance(node, ast.Call):
        f = node.func
        return isinstance(f, ast.Name) and f.id == "len" or isinstance(f, ast.Attribute) and f.attr == "count"
    return isinstance(node, ast.Attribute) and node.attr in ("size", "shape")
_SUM_WORDS = {"sum", "nansum", "cumsum"}


# methods that keep a frame's columns its points (each column on its own), so a .sum(axis=1) after them still
# adds one instant's points; anything else (.T, a reshape, .values, a stack) may make them readings
_ELEMENTWISE = {"diff", "clip", "abs", "fillna", "ffill", "bfill", "where", "mask", "astype", "round",
                "interpolate", "dropna"}


def _frame_root(node, frames) -> str | None:
    """The input frame (a name in `frames`) whose points `node` still has as its columns, or None."""
    while isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute) and node.func.attr in _ELEMENTWISE:
        node = node.func.value
    return node.id if isinstance(node, ast.Name) and node.id in frames else None


def across_sums(expr: str, frames) -> list[tuple[str, str]]:
    """[(frame, source)] for each .sum(axis=1 or "columns") in `expr` that adds up one instant's points of an
    input frame (a name in `frames`, maybe through elementwise methods: _ELEMENTWISE)."""
    try:
        tree = ast.parse(expr, "<calc>", "exec")
    except SyntaxError:
        return []
    out = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute) and node.func.attr == "sum":
            ax = {k.arg: k.value for k in node.keywords}.get("axis")
            root = _frame_root(node.func.value, frames)
            if isinstance(ax, ast.Constant) and ax.value in (1, "columns") and root:
                out.append((root, ast.unparse(node)[:80]))
    return out


def sums(expr: str, frames=()) -> str | None:
    """The first construct in `expr` that adds values up over time or readings, or None: a .sum() (a resample's, a
    rolling's, a group's), cumsum, .agg/.apply/.transform/.pipe of sum or "sum", np.sum, np.add.reduce, a builtin
    sum (a comprehension's), functools.reduce, math.fsum, a dot or matrix product, a running total in a loop (+=), or
    "sum" by name (getattr). A sum over one instant's points of an input frame in `frames` (across_sums) is not one:
    may_sum_across judges those."""
    try:
        tree = ast.parse(expr, "<calc>", "exec")
    except SyntaxError:
        return None
    across: set[int] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute) and node.func.attr == "sum":
            ax = {k.arg: k.value for k in node.keywords}.get("axis")
            if isinstance(ax, ast.Constant) and ax.value in (1, "columns") and _frame_root(node.func.value, frames):
                across.add(id(node.func))  # an input frame's points at one instant: not over time (on a reshape or
                # a transpose it may be, so only on an input frame by name)
        if isinstance(node, (ast.Attribute, ast.Name)) and id(node) not in across and _is_sum_name(node):
            return ast.unparse(node)[:80]
        elif isinstance(node, ast.Constant) and isinstance(node.value, str) and node.value in _SUM_WORDS:
            return repr(node.value)
        elif isinstance(node, ast.BinOp) and isinstance(node.op, ast.MatMult) or isinstance(node, ast.AugAssign) and isinstance(node.op, ast.Add):
            return ast.unparse(node)[:80]
        elif isinstance(node, ast.BinOp) and isinstance(node.op, ast.Mult) and (_is_count(node.left) or
                                                                                _is_count(node.right)):
            return ast.unparse(node)[:80]  # a mean times how many: a sum
        elif isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and node.func.id == "getattr" and \
                len(node.args) > 1 and not isinstance(node.args[1], ast.Constant):
            return ast.unparse(node)[:80]  # a name it can't read: it may be "sum"
    return None


NOT_TRUSTED = "not trusted: saved before the sum check, re-save the calc"
LIBRARY_UPGRADER = "library upgrade"  # who saves a library calc's upgrade (calc_library.upgrade); no account's name


def untrusted(d: dict) -> str | None:
    """Why a saved calc's figures can't be trusted, or None: its definition fails today's never-sum check on its
    figures themselves (a fold or an expression adding up what doesn't add: 1680 °F, kW summed to 4x). Such a calc
    was saved before the check; it isn't run (calc_engine), and what it stored is marked with this on every surface
    that shows it (the Calcs page, KPI and chart tiles, reports, hisRead), never deleted (review 5 of 8d8bd24). A
    roll-up by sum alone isn't this: each day's figure is right, and the KPI averages it, saying so (kpis)."""
    if not isinstance(d, dict) or d.get("shape") == "periods":
        return None
    try:
        no_sum({**d, "kpi": {**d["kpi"], "rollup": "mean"}} if isinstance(d.get("kpi"), dict) else d, d.get("unit"))
    except CalcError as exc:
        return f"{NOT_TRUSTED} ({exc})"
    return None


_CALC_OF = re.compile(r"^urn:point:calc(?:/|~2F)(\d+)(?:/|~2F)")

_COMPUTING = threading.local()  # outputs_state is being worked out on this thread: its own reads aren't marked retired


def computing_outputs() -> bool:
    # while a noting reads the graph (_closure) too: what it binds is the noting's own question (every target that
    # reads the points about to be noted), asked once per noting, never the shown outputs' marks per read
    return bool(getattr(_COMPUTING, "on", False) or getattr(_NOTING, "on", False))


def outputs_state(app) -> dict:
    """The one reading of which calc outputs are computed (review 6 of 3e44df3, HIGH-1): {"bound": {uri: calc id},
    "retired": {uri: why}, "off": {uri: calc name}, "deleted": {uri: calc id}}. An output is a calc's while the
    calc's CURRENT version binds it (bind); one the current version no longer binds (a library upgrade that counts
    the site meter alone, a target taken out) keeps its history, is never a KPI's member, and reads "retired: no
    longer computed by <calc> since v<N>" wherever it is shown (history.output_marks). A switched-off calc's
    outputs stay bound, so they stay KPI members, and are in "off" too: what they stored counts for the days it
    covers, the days after are not computed, "calc switched off" (review 7, HIGH-A; the engine switches off a calc
    that keeps failing, so nobody need have chosen it). A deleted calc's outputs are retired, and in "deleted":
    a KPI site that drops out with them is still said (kpis). Worked out once per graph generation and calcs'
    versions, and kept on the app."""
    with app.pool.connection() as conn:
        rows = conn.execute("SELECT c.id, c.name, c.version, c.enabled, v.definition FROM calcs c JOIN calc_versions v "
                            "ON v.calc_id = c.id AND v.version = c.version ORDER BY c.id").fetchall()
        mg = _gen(conn)  # what is known mixed (state): a noting committed by any thread or process changes it
    key = (app.store.generation, mg, tuple((r[0], r[2], r[3]) for r in rows))
    memo = getattr(app, "_outputs_state", None)
    if memo is not None and memo[0] == key:
        return memo[1]
    from baler import haystack_api as ha

    fell = getattr(_FELL_BACK, "on", False)
    _FELL_BACK.on = False  # set again below if any read of this one was answered with its noting unwritten
    _COMPUTING.on = True
    try:
        outs = {ha.ref_to_uri(r["id"].id) for r in app.backend.read_filter("point and calcId", None)}
        calcs_by = {r[0]: r for r in rows}
        binds: dict[int, dict] = {}
        unfit: dict[int, str] = {}  # a calc none of whose targets fits: it computes nothing, and why
        for r in rows:
            if r[3]:
                try:
                    b = binds[r[0]] = bind(app, json.loads(r[4]), r[0])
                except CalcError:
                    continue
                if b["targets"] and not b["fits"]:
                    why = next(p for x in b["bound"] for p in x["problems"])
                    unfit[r[0]] = (f"not computing: none of its {b['targets']} target{'s' if b['targets'] != 1 else ''} "
                                   f"fits ({why})")
        bound: dict[str, int] = {}
        retired: dict[str, str] = {}
        off: dict[str, str] = {}
        deleted: dict[str, int] = {}
        mine: dict[int, list[str]] = {}
        for u in outs:
            cid = calc_of(u)
            if cid is not None:
                mine.setdefault(cid, []).append(u)
        for cid, us in sorted(mine.items()):
            r = calcs_by.get(cid)
            if r is None:
                retired.update({u: f"retired: no longer computed, its calc #{cid} was deleted" for u in us})
                deleted.update({u: cid for u in us})
                continue
            try:
                now = {b["output"] for b in (binds.get(cid) or bind(app, json.loads(r[4]), cid))["bound"]}
            except CalcError:
                now = set(us)  # can't be bound now (its filter's own error): as it was
            bound.update({u: cid for u in us if u in now})
            if not r[3]:  # switched off: still its outputs, not computed now
                off.update({u: r[1] for u in us if u in now})
            gone = [u for u in us if u not in now]
            if not gone:
                continue
            with app.pool.connection() as conn:
                older = conn.execute("SELECT version, definition FROM calc_versions WHERE calc_id = ? AND version < ? "
                                     "ORDER BY version DESC", (cid, r[2])).fetchall()
            was: dict[int, set] = {}
            for u in gone:
                since = 1
                for v, x in older:  # the version after the last one that bound it
                    if v not in was:
                        try:
                            was[v] = {b["output"] for b in bind(app, json.loads(x), cid)["bound"]}
                        except (CalcError, KeyError, ValueError):
                            was[v] = set()
                    if u in was[v]:
                        since = v + 1
                        break
                retired[u] = f"retired: no longer computed by {r[1]} since v{since}"
        # names: each calc's current name (a KPI's members are its calc's by the calc, not by the name their
        # records carry); shared: the computed points in no total, and why (shared)
        # shared also holds a calc target computing again from sound inputs (recomputing): no figure from it yet;
        # suspected: a script's point with two names on it, shown with a caution; without: an output computed
        # without a mixed point its filter or `all` input matched, and which
        me = weakref.ref(app)
        st = state(app)
        without: dict[str, list[str]] = {}
        for b in binds.values():
            for x in b["bound"]:
                if x.get("left_out") and x.get("output"):
                    without[x["output"]] = x["left_out"]
        out = {"bound": bound, "retired": retired, "off": off, "deleted": deleted, "unfit": unfit,
               "names": {r[0]: json.loads(r[4]).get("name") or r[1] for r in rows},
               "shared": {**{u: x["says"] for u, x in shared(app).items()},
                          **{u: _recompute_says(app, u, r, None) for u, r in st["recomputing"].items()}},
               "suspected": {u: caution(app, u) for u in st["suspected"]}, "without": without,
               "shared_says": lambda u: shared_says(me(), u)}  # for who is asking (history.output_marks)
    finally:
        _COMPUTING.on = False
    out["fell_back"] = bool(getattr(_NOTING, "on", False) or getattr(_FELL_BACK, "on", False))
    if not out["fell_back"]:
        app._outputs_state = (key, out)  # never one read with a noting unwritten (state): it would outlive it
    _FELL_BACK.on = fell or getattr(_FELL_BACK, "on", False)
    return out


FRESH_PERIODS = 2  # a calc output's newest figure is current until this many of its periods after it began


def stale(last_ms: int | None, interval_s: int | None, at_ms: int) -> bool:
    """Whether an output whose newest figure began at `last_ms` is past its freshness budget at `at_ms`: the one
    budget (review 7, HIGH-A addendum). A daily figure stands for its own day and is the newest there can be while
    the next day is in progress; once a whole period has ended with no figure after it, it is stale, so it is
    never shown or totalled as current. None (nothing stored) is stale."""
    if last_ms is None:
        return True
    return last_ms + FRESH_PERIODS * int(interval_s or 86400) * 1000 <= at_ms


def calc_of(uri: str) -> int | None:
    """The calc whose output `uri` is (a URI, or its ref text), or None."""
    m = _CALC_OF.match(str(uri or ""))
    return int(m.group(1)) if m else None


def _effective_unit(d: dict, unit: str | None) -> str | None:
    """The calc's own unit, or else its inputs' (all of one unit; an Energy input's kWh), or None."""
    if unit:
        return unit
    got = set()
    for b in (d.get("inputs") or {}).values():
        if isinstance(b, dict) and "energy" in b:
            got.add("kWh")
        elif isinstance(b, dict) and b.get("unit"):
            got.add(b["unit"])
        else:
            return None
    return got.pop() if len(got) == 1 else None


def _frames(d: dict, row: dict | None) -> dict:
    """{input name: its points' unit (None: not known)} for the calc's frame inputs ("all", "energy"): from the
    bound row when given (the points' own unit, or the one they're converted to), else the input's declared one."""
    out = {}
    for n, b in (d.get("inputs") or {}).items():
        if isinstance(b, dict) and ("all" in b or "energy" in b):
            got = ((row or {}).get("inputs") or {}).get(n) or {}
            out[n] = got.get("unit") or ("kWh" if "energy" in b else b.get("unit"))
    return out


def no_sum(d: dict, unit: str | None, where: str = "", row: dict | None = None) -> None:
    """CalcError when the calc adds up figures that may not be added: one instant's points of a frame input whose
    unit isn't extensive across points (may_sum_across; an unknown unit, or none once bound, is refused), or, over
    time, figures of its effective unit (may_sum): a fold or a roll-up by sum, or any summing construct in the
    expression, whatever the fold (sums)."""
    frames = _frames(d, row)
    for n, src in across_sums(d.get("expr") or "", frames):  # whatever the fold: the expression runs under any
        if frames[n] is None and row is None:
            continue  # its points' unit is known once bound (_check_units asks again then)
        why = may_sum_across(frames[n])
        if why:
            raise CalcError(f"the expression adds up the points of {n}{where} at one instant ({src}), which means "
                            f"nothing: {why}. Average them (mean(axis=1))")
    eff = _effective_unit(d, unit)
    why = may_sum(eff)
    if why is None:
        return
    shown = eff or "figures with no unit"
    if (d.get("kpi") or {}).get("rollup") == "sum":
        raise CalcError(f"rollup sum adds {shown}{where} across days and sites, which means nothing: {why}. Use "
                        "mean, area_mean, worst or latest")
    if d.get("fold") == "sum":
        raise CalcError(f"fold sum adds {shown}{where} within each interval, which means nothing: {why}. Use mean, "
                        "max, min or last")
    got = sums(d.get("expr") or "", frames)  # whatever the fold: a cumsum under fold mean still adds up
    if got:
        raise CalcError(f"the expression adds up {shown}{where} ({got}), which means nothing: {why}. Average it "
                        "(mean), or give the calc a unit that adds (kWh, m³, kg, count, h, $)")


GOAL_PARAMS = ("goal", "goal_band")  # a KPI's goal, as parameters: overridden per site, never recomputed (kpis.py)


def _kpi_view(d: dict, k: dict) -> None:
    """A KPI's own view (design F): what it is normalised by, in which area unit and degree-day base, and its goal
    with a band. Each is kept out of the definition unless given, so a KPI saved before them is unchanged."""
    from baler.single import kpis

    try:  # the roll-up as declared, or a safe default (a percentage is never summed): kpi_rollup, #412
        kpi_rollup.declare(d, k)
    except ValueError as exc:
        raise CalcError(f"kpi: {exc}") from None
    if "normalise" in k:
        try:
            d["kpi"]["normalise"] = kpis.parse_normalise(k["normalise"], d)
        except kpis.KpiError as exc:
            raise CalcError(f"kpi: {exc}") from None
    if "area_unit" in k:
        if not isinstance(k["area_unit"], str) or units.dimension(k["area_unit"]) != "area":
            raise CalcError("kpi: area_unit is a unit of area (ft², m²)")
        d["kpi"]["area_unit"] = units.name(k["area_unit"])
    if "dd_base" in k:
        b = k["dd_base"]
        if not isinstance(b, dict) or not number_ok(b.get("value"), -100, 200) or units.name(b.get("unit")) not in ("°F", "°C"):
            raise CalcError("kpi: dd_base is {value, unit: °F or °C}: the degree days' base temperature")
        d["kpi"]["dd_base"] = {"value": b["value"], "unit": units.name(b["unit"])}
    if "goal" in k:
        g = k["goal"]
        if not isinstance(g, dict) or not number_ok(g.get("value")) or not number_ok(g.get("band", 0), 0):
            raise CalcError("kpi: goal is {value, band}: a number, and how far on the wrong side of it is still near "
                            "(0 or more, in the goal's unit)")
        taken = [p for p in GOAL_PARAMS if p in d["params"] or p in d["inputs"]]
        if taken:
            raise CalcError(f"kpi: a goal is kept as the parameters {' and '.join(GOAL_PARAMS)}: "
                            f"{', '.join(taken)} is already an input or parameter")
        used = sorted(set(re.findall(r"\b(goal|goal_band)\b", d["expr"])))
        if used:
            raise CalcError(f"kpi: the expression uses {' and '.join(used)}: a goal judges the KPI's values, it isn't "
                            "an input to them (its overrides recompute nothing). Give the expression a parameter of "
                            "its own")
        d["kpi"]["goal"] = {"value": g["value"], "band": g.get("band", 0)}
        unit = kpis.home_unit(d)
        d["params"]["goal"] = {"type": "number", "doc": f"the goal for {d['name']}, in {unit}", "unit": unit,
                               "default": g["value"]}
        d["params"]["goal_band"] = {"type": "number", "doc": "how far on the wrong side of the goal is still near",
                                    "unit": unit, "min": 0, "default": g.get("band", 0)}


# ------------------------------------------------------------------ binding

def _uri(r) -> str:
    from baler import haystack_api as ha

    return ha.ref_to_uri(r["id"].id)


def _unit_of(r) -> str | None:
    u = r.get("unit")
    return units.name(str(u)) if u else None


def bind(app, d: dict, calc_id: int | None = None, raw: bool = False) -> dict:
    """Which targets the calc applies to and, for each, the point bound to each input (with the unit
    conversion it needs), or why it is left out. Nothing is stored. A point with a mixed history (state) is never
    bound: a filter or `all` input takes the others it matches (the row's `left_out` names it), a reference to one
    is a problem, and an input computing again (recomputing) waits. `raw`: as if no point were mixed (readers:
    what the calc read before)."""
    try:
        targets = app.backend.read_filter(d["targets"], None)
    except Exception as exc:  # noqa: BLE001 - the filter's own error, said as the calc's
        raise CalcError(f"targets: {exc}") from None
    if d.get("pick") == "site meters":  # of those, the site's meters as the Energy view counts them
        from baler.single.energy import site_meters

        targets = site_meters(targets)
    cache: dict[str, list] = {}

    def matching(flt: str) -> list:
        if flt not in cache:
            try:
                cache[flt] = app.backend.read_filter(f"point and ({flt})", None)
            except Exception as exc:  # noqa: BLE001
                raise CalcError(f"input filter {flt!r}: {exc}") from None
        return cache[flt]

    refs: dict[str, object] = {}
    for name, spec in d["inputs"].items():
        if "ref" in spec:
            try:  # a ref that isn't a record id is the caller's mistake (400), not a server error (review L13)
                got = app.backend.read_filter(f"id=={_hq.ref(spec['ref'])}", 1)
            except _hq.HisQueryError as exc:
                raise CalcError(f"input {name!r}: {exc}") from None
            if not got:
                raise CalcError(f"input {name!r}: no record @{spec['ref']}")
            refs[name] = got[0]
    st = None if raw else state(app)
    held = {} if st is None else st["mixed"]  # points with a mixed history: no calc reads one
    again = {} if st is None else st["recomputing"]  # targets computing again: what reads them waits for them
    out_of = output_uri if raw else (lambda c, t: output_of(app, c, t))
    out = []
    for t in sorted(targets, key=lambda r: str(r["id"].id)):
        tid = str(t["id"].id)
        site = "site" in t
        row = {"target": _uri(t), "dis": t.get("dis") or tid, "inputs": {}, "problems": [],
               "tz": t.get("tz") if isinstance(t.get("tz"), str) else None,
               "site": str(t["siteRef"].id) if t.get("siteRef") is not None else None,
               "output": out_of(calc_id, _uri(t)) if calc_id is not None else None}
        for name, spec in d["inputs"].items():
            if "energy" in spec:
                sid = tid if site else row["site"]
                pts = _meter_points(app, sid) if sid else []
                if not pts:
                    row["problems"].append(f"no site meter with energy or power points for {name}")
                    continue
                row["inputs"][name] = {"energy": "daily", "site": sid, "points": pts, "dis": "site meter",
                                       "unit": "kWh"}
                continue
            if "all" in spec:
                owner = "siteRef" if site else "equipRef"
                cands = sorted((r for r in matching(spec["all"]) if str(getattr(r.get(owner), "id", "")) == tid),
                               key=lambda r: str(r["id"].id))
                gone = [r for r in cands if _uri(r) in held]  # a mixed history is no point to read: its owners'
                cands = [r for r in cands if _uri(r) not in held]  # own points, matched beside it, are
                if not cands:
                    row["problems"].append(f"no point for {name} ({spec['all']})" + _held_said(gone))
                    continue
                us = {_unit_of(r) for r in cands}
                b = {"points": [_uri(r) for r in cands], "dis": f"{len(cands)} points",
                     "unit": next(iter(us)) if len(us) == 1 else None}
                want = spec.get("unit")
                if want or len(us) > 1:
                    b["convert_each"], bad = {}, []
                    to = want or next(u for u in sorted(us, key=str) if u)
                    for r in cands:
                        try:
                            sc, o = units.factor(_unit_of(r), to)
                        except units.UnitError:
                            bad.append(r.get("dis") or str(r["id"].id))
                            continue
                        if (sc, o) != (1.0, 0.0):
                            b["convert_each"][_uri(r)] = {"scale": sc, "offset": o}
                    if bad:
                        row["problems"].append(f"{name}: {', '.join(bad[:3])} not convertible to {to}")
                        continue
                    b["unit"] = to
                _left(row, b, gone)
                row["inputs"][name] = b
                continue
            if "calc" in spec:
                row["inputs"][name] = {"calc": int(spec["calc"]), "point": out_of(int(spec["calc"]), _uri(t))}
                continue
            gone = []
            if "ref" in spec:
                cands = [refs[name]]
            else:
                owner = "siteRef" if site else "equipRef"
                cands = [r for r in matching(spec["filter"]) if str(getattr(r.get(owner), "id", "")) == tid]
                gone = [r for r in cands if _uri(r) in held]  # never picked: a sound point it matches is
                cands = [r for r in cands if _uri(r) not in held]
                if not cands and gone:
                    row["problems"].append(f"input {name} matches only a point with a mixed history"
                                           f"{_held_said(gone)}: nothing is computed from it")
                    continue
            if not cands:
                row["problems"].append(f"no point for {name} ({spec.get('filter') or '@' + spec.get('ref', '')})")
                continue
            cands.sort(key=lambda r: str(r["id"].id))
            p = cands[0]
            b = {"point": _uri(p), "dis": p.get("dis") or str(p["id"].id), "unit": _unit_of(p)}
            if len(cands) > 1:
                b["note"] = f"{len(cands)} points match; using {b['dis']}"
            want = spec.get("unit")
            if want:
                try:
                    s, o = units.factor(b["unit"], want)
                except units.UnitError:
                    row["problems"].append(f"{name}: {b['dis']} is in {b['unit'] or 'no unit'}, not convertible to {want}")
                    continue
                if (s, o) != (1.0, 0.0):
                    b["convert"] = {"from": b["unit"], "to": want, "scale": s, "offset": o}
            _left(row, b, gone)
            row["inputs"][name] = b
        for name, b in row["inputs"].items():  # nothing is computed from a mixed history (Baler#414)
            bad = [u for u in [b.get("point"), *(b.get("points") or [])] if u and u in held]
            if bad:  # named as well as by id: the status line says which point it is
                said = [f"{b['dis']} ({u})" if b.get("dis") and u == b.get("point") else u for u in bad]
                row["problems"].append(f"input {name} reads a point with a mixed history ({SHARED}: "
                                       f"{', '.join(said)}): nothing is computed from it")
            wait = [u for u in [b.get("point"), *(b.get("points") or [])] if u and u in again]
            if wait:  # computed again after reading a mixed point: read once it has, never from what it had
                row["problems"].append(f"input {name} waits: {', '.join(wait)} is {RECOMPUTING} (it read a point "
                                       "with a mixed history)")
        out.append(row)
    if d.get("shape") != "periods":  # periods are kept by point, not on an output
        _one_output_each(app, calc_id, out)  # a preview (no calc yet) too: what fits before a save fits after it
    fits = [r for r in out if not r["problems"]]
    return {"targets": len(out), "fits": len(fits), "bound": out}


def _left(row: dict, b: dict, gone: list) -> None:
    """A filter or `all` input computed without the mixed points it matched: said on the row (the calc page, and
    the KPI's note beside the figure: outputs_state "without")."""
    if gone:
        said = [f"{r.get('dis') or r['id'].id} ({_uri(r)})" for r in gone]
        row.setdefault("left_out", []).extend(said)
        b["note"] = "; ".join(x for x in (b.get("note"), f"left out, a mixed history: {', '.join(said)}") if x)


def _held_said(gone: list) -> str:
    return f" ({SHARED}: {', '.join(_uri(r) for r in gone)})" if gone else ""


def _one_output_each(app, calc_id: int | None, rows: list[dict]) -> None:
    """An output is named by its calc and its target's id past the kind (output_uri), so a site and an equip of one
    key (urn:site:plant, urn:equip:plant) under one calc name the same point. Never two histories in one: the
    target that already holds values there keeps it, any other is left out, with the reason. Neither computed
    yet (a preview, with no calc, is that): both are left out. An output both were computed into before this
    check is noted mixed (mixed): nothing more is written into it, and each target has a point of its own
    (output_of), so there is no clash left to refuse."""
    by: dict[str, list[dict]] = {}
    for r in rows:
        by.setdefault(r["output"] or output_uri(0, r["target"]), []).append(r)
    clash = [rs for rs in by.values() if len(rs) > 1]
    if not clash:
        return
    has = set()
    if calc_id is not None:
        with app.pool.connection() as conn:
            has = {r[0] for r in conn.execute("SELECT DISTINCT target FROM calc_spans WHERE calc_id = ?", (calc_id,))}
    for rs in clash:
        kept = [r for r in rs if r["target"] in has]
        for r in rs:
            others = ", ".join(x["target"] for x in rs if x is not r)
            if len(kept) != 1 or kept[0] is not r:
                r["problems"].append(f"shares its output point with {others} (their ids differ only in kind): leave "
                                     "one out of the calc's targets")


def output_of(app, calc_id: int, target: str) -> str:
    """The point calc `calc_id` writes for `target` on this install: output_uri, unless that point holds a mixed
    history (mixed). Then nothing more goes into it, ever: each target writes a point of its own, named by its kind
    too (calc/7/works/.site, calc/7/works/.equip), computed again from the inputs."""
    plain = output_uri(calc_id, target)
    if plain not in mixed(app):
        return plain
    return f"{plain}/.{target.split(':', 2)[1]}"


def point_owners(app, uri: str) -> list[str]:
    """The records a point hangs off (its equip or site), as URIs: one, or none; more is two owners' values in
    one history."""
    from baler import sparql_terms as sq

    rows = app.store.select(f"SELECT ?o WHERE {{ {sq.iri(uri)} <https://brickschema.org/schema/Brick#isPointOf> ?o }}")
    return sorted({r["o"]["value"] for r in rows})


SHARED = "shared point left out"  # how every total that leaves one out says so (kpis: left_out's reason)
RECOMPUTING = "being computed again"  # a calc target computed from a point since found mixed (recomputing)
_IS_POINT_OF = "https://brickschema.org/schema/Brick#isPointOf"
_DIS = "urn:baler:haystack#dis"
NOTE_WAIT_MS = 250  # how long a read waits for the write lock to note a mixed point before it reads on without
FALLBACK_S = 1.0  # how long one thread reuses its own fallback answer before it tries the noting again
SWAP_WAIT_MS = 30000  # how long an accept or rollback waits for it (the usual timeout) before it refuses
WAITING_DB = ("waiting for the database: another writer holds it, so a point found to hold a mixed history can't be "
              "noted yet, and this calc reads it")

_NOTING = threading.local()  # on while a noting reads the graph (_closure): a state() inside never notes again
_FELL_BACK = threading.local()  # on once a read was answered without its noting committed: nothing is memoised


_WAITING: dict[tuple[str, int], float] = {}  # (database, calc id): the engine left it for a writer that holds the lock


def waits(app, cid: int) -> bool:
    """The engine, before a live or staged run of calc `cid`: True if a noting that touches it (a point it reads
    found to hold a mixed history, or one computed from one) is not written yet and the writer that holds the
    database is still on it past NOTE_WAIT_MS. Nothing of it is computed until that noting is written; its status
    says why (WAITING_DB). A calc that no unwritten noting touches never waits."""
    key = (app.pool.path, cid)
    st = state(app)
    if not st["committed"] and cid in st["pending"]:
        try:
            state(app, wait="short")
        except Busy:
            _WAITING[key] = time.time()
            return True
    _WAITING.pop(key, None)
    return False


def waiting(path: str, cid: int) -> bool:
    return (path, cid) in _WAITING


class Busy(CalcError):
    """A mixed point could not be noted yet (another writer holds the database): what needs it noted first (an
    accept, a rollback, the engine for the calcs it touches) does not go on without it."""


def _mixed_evidence(app, known: set) -> tuple[dict[str, dict], dict[str, dict]]:
    """Every stored record of who wrote into a computed point, where it shows more than one writer: ({point: {writer
    URI: name}} from the graph, the same from calc_spans). The graph: the records the point hangs off now
    (isPointOf: a snapshot two owners wrote is linked to both). calc_spans: the targets a calc computed whose
    output_uri is one point (the engine linked only the first, so the graph shows one owner); only for a point not
    noted mixed yet, since once it is, each target writes its own point and its span is no longer evidence."""
    from baler import haystack_api as ha
    from baler import sparql_terms as sq

    graph: dict[str, dict] = {}
    for r in app.store.select(f"SELECT ?p ?o ?od WHERE {{ ?p {sq.iri(_IS_POINT_OF)} ?o . ?p {sq.iri(_IS_POINT_OF)} ?x . "
                              'FILTER(?o != ?x && STRSTARTS(STR(?p), "urn:point:")) '
                              f"OPTIONAL {{ ?o {sq.iri(_DIS)} ?od }} }}"):
        if ha.is_computed(r["p"]["value"]):
            graph.setdefault(r["p"]["value"], {})[r["o"]["value"]] = (r.get("od") or {}).get("value")
    by: dict[str, set] = {}
    with app.pool.connection() as conn:
        for cid, target in conn.execute("SELECT DISTINCT calc_id, target FROM calc_spans WHERE target != '*'"):
            by.setdefault(output_uri(cid, target), set()).add(target)
    spans = {p: dict.fromkeys(sorted(ts)) for p, ts in by.items() if len(ts) > 1 and p not in known}
    dis = _dis_of(app, sorted({t for ws in spans.values() for t in ws}))
    return graph, {p: {t: dis.get(t) for t in ws} for p, ws in spans.items()}


def old_slug(name: str) -> str:
    """A snapshot's name as the server before Baler#414 put it in the point's id (script.derive_point then)."""
    return re.sub(r"[^A-Za-z0-9_.-]+", "-", name).strip("-").lower()[:80]


def _suspect_evidence(app) -> dict[str, list[str]]:
    """{point: names}: a script's point (derived/...) whose record holds two names that both spell its id as the
    server before Baler#414 made it (each write added its name to the one record). A script that corrected a
    name's capitals leaves the same as two series merged by their punctuation: which it is, only an admin knows."""
    from baler import sparql_terms as sq

    named: dict[str, set] = {}
    for r in app.store.select(f"SELECT ?p ?d WHERE {{ ?p {sq.iri(_DIS)} ?d . ?p {sq.iri(_DIS)} ?e . "
                              'FILTER(?d != ?e && STRSTARTS(STR(?p), "urn:point:derived/")) }'):
        named.setdefault(r["p"]["value"], set()).add(r["d"]["value"])
    named = {p: sorted(n for n in ns if old_slug(n) == p.rsplit("/", 1)[-1]) for p, ns in named.items()}
    return {p: ns for p, ns in named.items() if len(ns) > 1}


def _dis_of(app, uris: list[str]) -> dict[str, str]:
    from baler import sparql_terms as sq

    if not uris:
        return {}
    return {r["o"]["value"]: r["d"]["value"] for r in app.store.select(
        f"SELECT ?o ?d WHERE {{ VALUES ?o {{ {sq.iris(uris)} }} ?o {sq.iri(_DIS)} ?d }}")}


def names_of(app, uri: str) -> set[str]:
    """The names (dis) a record holds: more than one where writes added a name beside the one there."""
    from baler import sparql_terms as sq

    return {r["d"]["value"] for r in app.store.select(f"SELECT ?d WHERE {{ {sq.iri(uri)} {sq.iri(_DIS)} ?d }}")}


def _read(conn) -> tuple[dict[str, dict], dict[str, dict], int]:
    rows = {r[0]: {"state": r[1], "writers": json.loads(r[2]), "names": json.loads(r[3] or "[]"),
                   "written": json.loads(r[4] or "[]"), "noted_at": r[5], "acknowledged_at": r[6],
                   "acknowledged_by": r[7], "reason": r[8]}
            for r in conn.execute("SELECT point, state, writers, names, written, noted_at, acknowledged_at, "
                                  "acknowledged_by, reason FROM mixed_points")}
    rec = {r[2]: {"calc_id": r[0], "target": r[1], "source": r[3], "until": r[4], "noted_at": r[5]}
           for r in conn.execute("SELECT calc_id, target, point, source, until, noted_at FROM recomputing")}
    return rows, rec, _gen(conn)


def _gen(conn) -> int:
    got = conn.execute("SELECT v FROM meta WHERE k = 'mixed_gen'").fetchone()
    return int(got[0]) if got else 0


def _view(rows: dict, rec: dict, committed: bool = True, pending: frozenset = frozenset()) -> dict:
    return {"mixed": {p: r for p, r in rows.items() if r["state"] == "mixed"},
            "suspected": {p: r for p, r in rows.items() if r["state"] == "suspected"},
            "decided": {p: r for p, r in rows.items() if r["state"] == "one series"},
            "recomputing": rec, "committed": committed, "pending": pending}


def state(app, wait: str | None = None) -> dict:
    """What is known about computed points' histories (Baler#414), from the tables mixed_points and recomputing:
    {"mixed": {point: row}, "suspected": {point: row}, "decided": {point: row} (an admin said one series),
    "recomputing": {output point: {calc_id, target, source, until}}, "committed": whether all of it is written
    down, "pending": the calcs an unwritten noting touches}.

    "Mixed" is a fact about a point's history, not about today's graph: it is noted from every stored record of who
    wrote into the point (_mixed_evidence) the first time it is seen, and kept, so deleting an owner, moving the
    point or removing a link later never puts the mixed history back into a total. In the same transaction every
    calc target that read it (readers: as bind resolves its inputs, through any number of steps) has its values
    deleted and starts again (recomputing); a script's point with two names that both spell it is noted suspected.
    Looked for once per graph generation and change to those tables (meta.mixed_gen, counted by triggers).

    `wait`: None for a read: if another writer holds the lock past NOTE_WAIT_MS, this read still leaves every
    mixed point and every target computed from one out (nothing memoised, here or by anyone reading this answer),
    and the noting is tried again on the next read. "short" (the engine, for a calc a pending noting touches) or
    "long" (an accept or a rollback, the usual timeout): it waits that long, then raises Busy."""
    view = getattr(_NOTING, "view", None)
    if getattr(_NOTING, "on", False) and view is not None:
        return view  # a graph read the noting itself makes (_closure): what it is about to write, no scan again
    gen = app.store.generation
    with app.pool.connection() as conn:
        mg = _gen(conn)
    memo = getattr(app, "_mixed", None)
    if memo is not None and memo[0] == (gen, mg):
        return memo[1]
    fb = getattr(_FELL_BACK, "view", None)
    if wait is None and fb is not None and fb[0] == (id(app), gen, mg) and time.monotonic() < fb[1]:
        # this thread's own fallback a moment ago, nothing written since: the same answer (one page read binds
        # every calc, and must not wait NOTE_WAIT_MS for each); still a fallback, so nothing built on it is kept
        _FELL_BACK.on = True
        return fb[2]
    return _state(app, wait)


def _prepare(app, gen: int, mg: int) -> tuple:
    """The noting to write, from ONE scan of each kind of evidence: (rows, rec, fresh points {point: writers},
    suspected {point: names}, todo (_closure)). Kept on the app for the next attempt while the graph and the
    tables are as they were (a noting that lost the lock wait is not prepared again)."""
    prep = getattr(app, "_mixed_prep", None)
    if prep is not None and prep[0] == (gen, mg):
        return prep[1]
    with app.pool.connection() as conn:
        rows, rec, _mg = _read(conn)
    known = {p for p, r in rows.items() if r["state"] == "mixed"}
    graph, spans = _mixed_evidence(app, known)
    fresh = _fresh(rows, graph, spans)
    sus = {p: ns for p, ns in _suspect_evidence(app).items() if p not in rows}
    todo: list = []
    new = [p for p in fresh if p not in known]
    if new:
        # every calc target that reads what is about to be noted, through any number of steps: from the graph,
        # before the noting's transaction (a graph read may ask what is mixed, and must not wait on that
        # transaction). Every state() inside answers with what is about to be written: no scan, no second noting
        now = {**rows, **{p: _row_of(ws) for p, ws in fresh.items()}}
        todo = _noting(app, _view(now, rec, False), lambda: _closure(app, new, known | set(rec)))
    out = (rows, rec, graph, spans, fresh, sus, todo)
    app._mixed_prep = ((gen, mg), out)
    return out


def _row_of(ws: dict) -> dict:
    return {"state": "mixed", "writers": ws, "names": [], "written": [], "noted_at": None, "acknowledged_at": None,
            "acknowledged_by": None, "reason": None}


def _fresh(rows: dict, graph: dict, spans: dict) -> dict:
    """What the evidence shows that the table doesn't hold yet: {point: writers}."""
    out = {}
    for p in {*graph, *spans}:
        had = rows.get(p) if rows.get(p, {}).get("state") == "mixed" else None
        if had is None or not set(graph.get(p, {})) <= set(had["writers"]):
            out[p] = {**(had or {}).get("writers", {}), **spans.get(p, {}), **graph.get(p, {})}
    return out


def _noting(app, view: dict, f):
    """f() with every state() on this thread answered by `view` (what a noting is about to write)."""
    was = (getattr(_NOTING, "on", False), getattr(_NOTING, "view", None))
    _NOTING.on, _NOTING.view = True, view
    try:
        return f()
    finally:
        _NOTING.on, _NOTING.view = was


def _state(app, wait: str | None) -> dict:
    from baler.single import db

    # one thread prepares a noting at a time (the graph scans, the closure): the others wait for it and use what it
    # prepared (or the noting it wrote), never repeating the work. Only the preparing is under this lock, not the
    # noting's transaction (an accept waits SWAP_WAIT_MS for that; a page read never waits on it here)
    with app.__dict__.setdefault("_mixed_lock", threading.Lock()):
        gen = app.store.generation
        with app.pool.connection() as conn:
            mg = _gen(conn)
        memo = getattr(app, "_mixed", None)
        if memo is not None and memo[0] == (gen, mg):  # the thread that held the lock wrote it meanwhile
            return memo[1]
        rows, rec, graph, spans, fresh, sus, todo = _prepare(app, gen, mg)
    if not fresh and not sus:
        app._mixed = ((gen, mg), _view(rows, rec))
        return app._mixed[1]

    def unnoted(todo):  # this read, its noting not written: the points and the targets computed from them left out
        now = {**rows, **{p: _row_of(ws) for p, ws in fresh.items()}}
        more = {o: {"calc_id": c, "target": ts[0], "source": s, "until": None, "noted_at": None}
                for c, ts, o, s, vs in todo if o not in rec and not vs}
        _FELL_BACK.on = True
        return _view(now, {**rec, **more}, False,
                     frozenset({calc_of(p) for p in fresh} - {None} | {c for c, *_ in todo}))

    try:
        # The upgrade of an install the server before Baler#414 left behind, and every later noting: one
        # transaction (BEGIN IMMEDIATE takes the write lock before the read), so it is all done or none of it, and a
        # second thread or process noting at the same moment waits, reads what the first wrote, and finds nothing
        # left to do. Run again, it does nothing.
        with app.pool.connection() as conn:
            if wait == "long":
                conn.execute(f"PRAGMA busy_timeout={SWAP_WAIT_MS}")
            else:
                conn.execute(f"PRAGMA busy_timeout={NOTE_WAIT_MS}")
            try:
                with conn.transaction():
                    now, rec_now, _mg = _read(conn)
                    for p, ws in _fresh(now, graph, spans).items():
                        was = now.get(p, {}).get("state")
                        conn.execute("INSERT INTO mixed_points (point, state, writers, noted_at) VALUES (?, 'mixed', ?, ?) "
                                     "ON CONFLICT (point) DO UPDATE SET state = 'mixed', writers = excluded.writers, "
                                     "acknowledged_at = NULL, acknowledged_by = NULL, reason = NULL",
                                     (p, json.dumps(ws, sort_keys=True), time.time()))
                        if was != "mixed" and calc_of(p) is not None:
                            _start_over(conn, calc_of(p), sorted(ws), p)
                    for p, ns in sus.items():
                        conn.execute("INSERT INTO mixed_points (point, state, writers, names, noted_at) VALUES "
                                     "(?, 'suspected', ?, ?, ?) ON CONFLICT (point) DO NOTHING",
                                     (p, json.dumps(dict.fromkeys(point_owners(app, p)), sort_keys=True),
                                      json.dumps(ns), time.time()))
                    _spread(conn, todo, now, rec_now)
                    rows, rec, mg = _read(conn)
            finally:
                conn.execute("PRAGMA busy_timeout=30000")
    except Exception as exc:
        if not db.locked(exc):
            raise
        if wait is not None:
            raise Busy("another writer holds the database, so a point found to hold a mixed history can't be noted "
                       "yet, and this waits for that: try again") from None
        view = unnoted(todo)
        _FELL_BACK.view = ((id(app), gen, mg), time.monotonic() + FALLBACK_S, view)
        return view
    app.__dict__.pop("_mixed_prep", None)
    app._mixed = ((gen, mg), _view(rows, rec))
    return app._mixed[1]


def mixed(app, wait: str | None = None) -> dict[str, dict]:
    """The computed points known to hold more than one writer's values in one history (state): in no total, ever;
    nothing more is written into them (output_of, script.snapshot_topic)."""
    return state(app, wait)["mixed"]


def readers(app, defs: dict[int, list[tuple[dict, int | None]]]) -> dict[str, dict[tuple[int, int | None], set[str]]]:
    """{point: {(calc id, None for its live version or the staged version's number): its targets that read it}}:
    whose inputs bind resolves to it, by its own rules, as if no point were mixed (bind with raw: a calc input is
    its calc's output as named, a filter may pick a mixed point). Each definition is bound once (a noting's graph
    reads, once per noting). A rule (shape periods) keeps no output, so it is not one of them."""
    out: dict[str, dict[tuple[int, int | None], set[str]]] = {}
    for cid, ds in defs.items():
        for d, v in ds:
            if d.get("shape") == "periods":
                continue
            try:
                b = bind(app, d, cid, raw=True)
            except CalcError:
                continue
            for row in b["bound"]:
                for p in points_of(row):
                    out.setdefault(p, {}).setdefault((cid, v), set()).add(row["target"])
    return out


def _definitions(conn) -> dict[int, list[tuple[dict, int | None]]]:
    """Each calc's definitions that compute: (the current one, None) and (any staged beside it, its version)."""
    out: dict[int, list[tuple[dict, int | None]]] = {}
    for cid, defn, v in conn.execute(
            "SELECT c.id, v.definition, NULL FROM calcs c JOIN calc_versions v ON v.calc_id = c.id "
            "AND v.version = c.version UNION ALL SELECT s.calc_id, v.definition, s.version FROM calc_stage s "
            "JOIN calc_versions v ON v.calc_id = s.calc_id AND v.version = s.version "
            "WHERE s.kind = 'pending' AND s.state IN ('staging', 'ready')"):
        out.setdefault(cid, []).append((json.loads(defn), v))
    return out


def _closure(app, new: list[str], known: set) -> list[tuple[int, list[str], str, str, tuple]]:
    """Every calc target that reads a point about to be noted mixed (readers), and every one that reads what those
    computed, through any number of steps: [(calc id, its targets that read it, their output, the mixed point it
    was computed from, at however many steps, ())]. Only what a calc's LIVE version reads makes its output stale;
    a target only a version staged beside it reads is (calc id, targets, output, point, (those versions)): that
    stage starts over for those targets, nothing else (its output is not the live one, and nothing reads it).
    Read from the graph, before the noting's transaction."""
    if not new:
        return []
    with app.pool.connection() as conn:
        defs = _definitions(conn)
    done = set(known) | set(new)
    work = [(p, p) for p in new]
    out = []
    read = readers(app, defs)
    staged: dict[tuple[int, str], tuple[set, str, set]] = {}
    while work:
        p, root = work.pop()
        by = read.get(p, {})
        for (cid, v), ts in sorted(by.items(), key=lambda kv: (kv[0][0], kv[0][1] or 0)):
            if v is not None:  # a staged version reads it: those of its targets the live one doesn't read stage again
                for t in ts - by.get((cid, None), set()):
                    o = output_of(app, cid, t)
                    got = staged.setdefault((cid, o), (set(), root, set()))
                    got[0].add(t)
                    got[2].add(v)
                continue
            outs: dict[str, set[str]] = {}
            for t in ts:
                outs.setdefault(output_of(app, cid, t), set()).add(t)
            for o, tts in sorted(outs.items()):
                if o in done:
                    continue
                done.add(o)
                out.append((cid, sorted(tts), o, root, ()))
                work.append((o, root))
    live = {(c, o) for c, _t, o, *_ in out}
    out += [(c, sorted(ts), o, root, tuple(sorted(vs))) for (c, o), (ts, root, vs) in sorted(staged.items())
            if (c, o) not in live]
    return out


def _spread(conn, todo: list, rows: dict, rec: dict) -> None:
    """In the noting's transaction: every target _closure found reading a point just noted starts again. Its output
    is its own (not a shared point): only its values are stale, so they are deleted, its spans, failures and staging
    go (_start_over), and until it has computed its days again from sound inputs (recomputing: `until`, where its
    span reached) no figure is shown for it. One that can bind no sound input computes nothing, and says why."""
    from baler.single import calc_versions, history

    for cid, tts, o, src, vs in todo:
        if vs:  # only a version staged beside the live one reads it: that stage starts over for them, nothing else
            calc_versions.stage_again(conn, cid, f"staged from {src}, found to hold a mixed history or computed from "
                                      "one (Baler#414): staged again", tts, o, only=vs)
            continue
        if o in rec or rows.get(o, {}).get("state") == "mixed":
            continue
        ends = dict(conn.execute("SELECT target, max(end_ts) FROM calc_spans WHERE calc_id = ? AND target IN "
                                 f"({','.join('?' * len(tts))}) GROUP BY target", (cid, *tts)).fetchall())
        for t, until in ends.items():
            conn.execute("INSERT INTO recomputing (calc_id, target, point, source, until, noted_at) VALUES "
                         "(?, ?, ?, ?, ?, ?) ON CONFLICT (calc_id, target) DO NOTHING", (cid, t, o, src, until, time.time()))
        if ends:
            got = conn.execute("SELECT min(start_ts), max(end_ts) FROM calc_spans WHERE calc_id = ? AND target IN "
                               f"({','.join('?' * len(tts))})", (cid, *tts)).fetchone()
            # the calc's own output, deleted as the calc's (whoever's read found the point): never the reader's
            # writer, never nobody's; marked for the recompute (history._apply)
            with history.writer("machine", f"calc {cid}"):
                history.delete_point_history(conn, o)
            audit_calc(conn, cid, "computing again", "the engine",
                       {"targets": sorted(ends), "output": o, "deleted": {"from": got[0], "to": got[1]}, "point": src},
                       reason=f"computed from {src}, found to hold a mixed history (Baler#414): its values were "
                              "deleted and it computes them again from sound inputs")
        _start_over(conn, cid, tts, o)


def lift(app, cid: int, run: dict | None = None) -> None:
    """After a live run of calc `cid` (`run`, what it returned): a target computing again (recomputing) whose span
    has reached where it reached before is sound again, and shown; and once a run has computed as far as its
    inputs allow (not behind: one whose sound input ends early, or that has none, computes no further), the
    temporary state ends for all of them, and the ordinary status line says the rest (a mixed point left out, an
    input with no figure). Nothing for anyone to do."""
    caught_up = run is not None and not run.get("behind") and not run.get("catchup") and not run.get("idle")
    with app.pool.connection() as conn:
        rows = conn.execute("SELECT r.target, r.until, (SELECT max(end_ts) FROM calc_spans s WHERE s.calc_id = r.calc_id "
                            "AND s.target = r.target) FROM recomputing r WHERE r.calc_id = ?", (cid,)).fetchall()
        done = [t for t, until, end in rows if caught_up or (end is not None and end >= until)]
        if done:
            with conn.transaction():
                conn.executemany("DELETE FROM recomputing WHERE calc_id = ? AND target = ?", [(cid, t) for t in done])


def _start_over(conn, cid: int, targets: list[str], point: str) -> None:
    """A calc's targets start again (an output noted mixed, or computed from one): their spans go, and what was
    found failing for them; what every version staged beside it holds for those targets goes too (stage_again: a
    pending one stages them again, and is ready only once it has; kept values go for them). The calc's other
    targets keep theirs."""
    from baler.single import calc_versions

    conn.execute(f"DELETE FROM calc_spans WHERE calc_id = ? AND target IN ({','.join('?' * len(targets))})",
                 (cid, *targets))
    conn.execute(f"DELETE FROM calc_failed WHERE calc_id = ? AND target IN ({','.join('?' * len(targets))})",
                 (cid, *targets))
    calc_versions.stage_again(conn, cid, f"staged from {point}, found to hold a mixed history or computed from one "
                                         "(Baler#414): staged again", targets, point)


def _note_mixed(app, point: str, written: list[str] | None = None, who: str | None = None,
                why: str | None = None) -> bool:
    """`point` noted mixed now (a two-series point told: by its names written, `written`, or by an admin, `who` and
    `why`), with every calc target computed from it (_closure, _spread). False if it already was."""
    with app.pool.connection() as conn:
        rows, rec, _g = _read(conn)
    if rows.get(point, {}).get("state") == "mixed":
        return False
    now = {**rows, point: {**rows.get(point, _row_of({})), "state": "mixed"}}
    todo = _noting(app, _view(now, rec, False),
                   lambda: _closure(app, [point], {p for p, r in rows.items() if r["state"] == "mixed"} | set(rec)))
    with app.pool.connection() as conn, conn.transaction():
        rows, rec, _g = _read(conn)
        if rows.get(point, {}).get("state") == "mixed":
            return False
        if written is not None:
            conn.execute("UPDATE mixed_points SET state = 'mixed', written = ?, names = ?, acknowledged_at = NULL, "
                         "acknowledged_by = NULL, reason = NULL WHERE point = ?",
                         (json.dumps(written), json.dumps(written), point))
        else:
            conn.execute("UPDATE mixed_points SET state = 'mixed', acknowledged_at = ?, acknowledged_by = ?, reason = ? "
                         "WHERE point = ?", (time.time(), who, why, point))
        _spread(conn, todo, rows, rec)
    app.__dict__.pop("_mixed", None)
    return True


def note_written(app, point: str, name: str) -> bool:
    """A run writes `name` into the old point `point` that a suspected (or decided) row is about: the names written
    into it since the upgrade are kept, and two of them is certain: two series into one history, noted mixed at
    once (each name then has its own point). A run that writes only the name a rename left never trips it. True if
    it is mixed now."""
    with app.pool.connection() as conn:
        rows, _rec, _g = _read(conn)
    row = rows.get(point)
    if row is None or row["state"] == "mixed":
        return row is not None
    written = sorted(set(row["written"]) | {name})
    if len(written) < 2:
        if written != row["written"]:
            with app.pool.connection() as conn, conn.transaction():
                conn.execute("UPDATE mixed_points SET written = ? WHERE point = ?", (json.dumps(written), point))
        return False
    _note_mixed(app, point, written=written)
    return True


def decide(app, point: str, who: str, series: str, reason: str) -> dict:
    """An admin's word on a suspected point (a script's point written under two names that both spell it): "one"
    series (a rename): the caution goes and its figure stays; "two" series: it is mixed, in no total, with every
    calc target computed from it. The one place an admin changes whether a point is in a total: either answer is a
    true statement about data only the admin knows. Audited (write_audit), and the row keeps who and why."""
    row = state(app)
    got = row["suspected"].get(point) or row["decided"].get(point) or (
        row["mixed"].get(point) if said_two(row["mixed"].get(point)) else None)
    if got is None:
        raise NotFound("no suspected point of that id (GET /calcs/untracked lists them)")
    if series not in ("one", "two"):
        raise CalcError('series is "one" (a rename) or "two" (two series in one history)')
    if not str(reason or "").strip():
        raise CalcError("say why (reason): it goes in the audit")
    why = reason.strip()[:500]
    if series == "one" and got["state"] == "mixed":
        _one_after_all(app, point, who, why)
    elif series == "one":
        with app.pool.connection() as conn, conn.transaction():
            conn.execute("UPDATE mixed_points SET state = 'one series', acknowledged_at = ?, acknowledged_by = ?, "
                         "reason = ? WHERE point = ?", (time.time(), who, why, point))
        app.__dict__.pop("_mixed", None)
    else:
        _note_mixed(app, point, who=who, why=why)
    app.writes.audit(who, f"mixed-decide-{series}", point, None, reason=why)
    return {"point": point, "series": series, "by": who, "reason": why, "in_totals": series == "one"}


def said_two(r: dict | None) -> bool:
    """A mixed row an admin made by saying "two series" of a suspected point (decide), with nothing written since
    that proves it (two names written into it: note_written): the admin may say "one series" after all."""
    return bool(r and r["state"] == "mixed" and r["names"] and r["acknowledged_by"] and len(r["written"]) < 2)


def _one_after_all(app, point: str, who: str, why: str) -> None:
    """An admin's "two series" changed to "one": the point is in totals again, and every calc target computed from
    it while it was out (its values computed without it) starts over once more, as a noting does (_closure,
    _spread: deleted, audited, computing again)."""
    with app.pool.connection() as conn:
        rows, rec, _g = _read(conn)
    now = {**rows, point: {**rows[point], "state": "one series"}}
    known = {p for p, r in rows.items() if r["state"] == "mixed" and p != point}
    todo = _noting(app, _view(now, rec, False), lambda: _closure(app, [point], known))
    with app.pool.connection() as conn, conn.transaction():
        rows, rec, _g = _read(conn)
        if not said_two(rows.get(point)):
            raise CalcError("this point's state changed meanwhile (two names were written into it): it stays mixed")
        conn.execute("UPDATE mixed_points SET state = 'one series', acknowledged_at = ?, acknowledged_by = ?, "
                     "reason = ? WHERE point = ?", (time.time(), who, why, point))
        _spread(conn, todo, rows, {})  # those computing again already start over too: their values left it out
    app.__dict__.pop("_mixed", None)


def shared(app) -> dict[str, dict]:
    """The mixed points, every one of which is in no total: {uri: {"owners": the writers' URIs, "says": why, every
    writer named, "acknowledged": who acknowledged it, when and why, or None}}. Such a point is no KPI's member
    (kpis.membership), no input of a calc (bind), in no tile's series, sum or figure (script his_read), nothing more
    is written into it (output_of, script.snapshot_topic), every total that would have had it says so beside it,
    and the point carries the reason as sharedBy wherever it is shown (history.output_marks), as does a calc
    target computed from one while it computes again (recomputing). What a caller is told is shared_says."""
    return {p: {"owners": sorted(r["writers"]), "says": _says(app, p, r, None),
                "acknowledged": {"by": r["acknowledged_by"], "at": r["acknowledged_at"], "reason": r["reason"]}
                if r["acknowledged_at"] is not None else None}
            for p, r in mixed(app).items()}


def caution(app, uri: str) -> str | None:
    """The caution a suspected point's figure carries wherever it is shown, or None."""
    row = state(app)["suspected"].get(uri)
    if row is None:
        return None
    return (f"caution: this point was written under two names ({', '.join(row['names'])}); if they were two "
            "different series, this figure mixes them (an admin can say which, in Calculations)")


def _name(app, uri: str) -> str:
    got = sorted(names_of(app, uri))
    return got[0] if got else "this point"


def _says(app, point: str, row: dict, sc) -> str:
    from baler import haystack_api as ha
    from baler.single import access

    ns = row.get("names") or []
    name = " / ".join(ns) if len(ns) > 1 else _name(app, point)
    ws = row["writers"]
    seen = [u for u in sorted(ws) if not access.limited(sc) or sc.allows(u)]
    said = [ws[u] or "@" + ha.uri_to_ref(u) for u in seen]
    if len(set(said)) < len(said):  # two owners of one name (the case itself): each with its id
        said = [f"{ws[u]} (@{ha.uri_to_ref(u)})" if ws[u] else "@" + ha.uri_to_ref(u) for u in seen]
    hidden = len(ws) - len(seen)
    if hidden:  # a record outside the caller's sites is counted, never named
        said.append("another site" if hidden == 1 else f"{hidden} others")
    if len(ns) > 1:  # one owner's (or none's) two names that spell one point
        by = f" by {' and '.join(said)}" if said else ""
        return (f"{SHARED}: {name} were written{by} under {len(ns)} names into one history that can't be told "
                "apart, so it is in no total")
    return (f"{SHARED}: {name} was written by {' and '.join(said)} into one history that can't be told apart, so it "
            "is in no total")


def _recompute_says(app, point: str, row: dict, sc) -> str:
    from baler import haystack_api as ha
    from baler.single import access

    src = row["source"]
    owners = list((state(app)["mixed"].get(src) or {}).get("writers") or [])
    if access.limited(sc) and not all(sc.allows(u) for u in owners):
        what = "a point of another site's"
    else:
        what = f"{_name(app, src)} (@{ha.uri_to_ref(src)})"
    return (f"{RECOMPUTING}: {_name(app, point)} read {what}, which holds a mixed history; what it computed from it "
            "is gone, and no figure is shown until it has computed its days again from sound inputs (none, if it "
            "can't be computed without that point)")


def shared_says(app, uri: str, sc=None) -> str | None:
    """Why `uri` is in no total (a mixed point, or a target computed from one, computing again), for who is asking:
    the writers the caller may see are named, the rest only counted ("another site", "3 others"), with no name, id
    or URI. `sc`: the caller's scope; None: the caller of the request this thread is answering (script.STARTED_BY;
    none there: the engine's, every name)."""
    st = state(app)
    row, rec = st["mixed"].get(uri), st["recomputing"].get(uri)
    if row is None and rec is None:
        return None
    if sc is None:
        from baler.single import access, script

        claims = script.STARTED_BY.get()
        if isinstance(claims, dict) and claims.get("role"):
            sc = access.scope(app, claims)
        elif claims is not None:  # a request nobody is logged in for: no name at all
            sc = access.SiteScope(prefixes=(), sites=(), members=frozenset())
    return _says(app, uri, row, sc) if row is not None else _recompute_says(app, uri, rec, sc)


def acknowledge_mixed(app, point: str, who: str, reason: str) -> dict:
    """An admin's acknowledgement of a mixed point: it has been looked at, so it is no longer listed as needing
    attention. Nothing else changes: its history is in no total (no action returns a mixed history to one), it keeps
    its mark, and its owners go on writing their own points. Audited (write_audit), and the row keeps who and why."""
    if point not in mixed(app):
        raise NotFound("no mixed point of that id (GET /calcs/untracked lists them)")
    if not str(reason or "").strip():
        raise CalcError("say why (reason): it goes in the audit")
    why = reason.strip()[:500]
    with app.pool.connection() as conn, conn.transaction():
        conn.execute("UPDATE mixed_points SET acknowledged_at = ?, acknowledged_by = ?, reason = ? WHERE point = ?",
                     (time.time(), who, why, point))
    app.writes.audit(who, "mixed-acknowledge", point, None, reason=why)
    app.__dict__.pop("_mixed", None)
    return {"point": point, "acknowledged": True, "by": who, "reason": why, "in_totals": False}


def _meter_points(app, site: str) -> list[str]:
    """A site's meter points as the Energy page picks them (energy.TEMPLATE's _meter_points): its electric
    meters that aren't submeters, its siteMeter if it marks one; their energy and power points."""
    from baler.single.energy import site_meters

    ms = [m for m in site_meters(app.backend.read_filter("elec and meter and equip", None))
          if str(getattr(m.get("siteRef"), "id", "")) == site]
    ids = {str(m["id"].id) for m in ms}
    if not ids:
        return []
    pts = app.backend.read_filter("point and his and elec and (energy or power)", None)
    return sorted(_uri(p) for p in pts if str(getattr(p.get("equipRef"), "id", "")) in ids)


def points_of(row: dict) -> list[str]:
    """Every point a bound target reads, whatever the input's kind: for change tracking and data ends."""
    out = []
    for b in row["inputs"].values():
        out += b["points"] if "points" in b else [b["point"]]
    return out


# ------------------------------------------------------------------ store, versions, dependencies

def _deps(d: dict) -> set[int]:
    return {int(s["calc"]) for s in d["inputs"].values() if "calc" in s}


def _all(conn) -> dict[int, dict]:
    return {cid: json.loads(defn) for cid, defn in conn.execute(
        "SELECT c.id, v.definition FROM calcs c JOIN calc_versions v ON v.calc_id = c.id AND v.version = c.version")}


def check_cycle(conn, calc_id: int | None, d: dict) -> None:
    """CalcError naming the path if saving `d` as `calc_id` would make calcs depend on themselves."""
    defs = _all(conn)
    if calc_id is not None:
        defs[calc_id] = d
    for dep in _deps(d):
        if dep not in defs:
            raise CalcError(f"input calc:{dep}: no such calc")
        if defs[dep].get("shape") == "periods":  # its output is fault periods, not a point's history
            raise CalcError(f"input calc:{dep}: {defs[dep].get('name')} is a rule (periods): its fault periods "
                            "can't be read as an input yet, and the input would compute nothing")
    if calc_id is None:
        return  # a new calc: nothing can depend on it yet
    graph = {cid: _deps(x) for cid, x in defs.items()}

    def find(c: int, path: list[int]) -> list[int] | None:
        for n in sorted(graph.get(c, ())):
            if n == calc_id:
                return [*path, n]
            if n not in path:
                got = find(n, [*path, n])
                if got:
                    return got
        return None

    loop = find(calc_id, [calc_id])
    if loop:
        names = {cid: x["name"] for cid, x in defs.items()}
        raise CalcError("this would make a cycle: " + " → ".join(f"{names.get(c, c)} (calc {c})" for c in loop))


def _check_units(app, d: dict, cid: int | None) -> None:
    """CalcError if the expression's unit, worked through from the inputs' (calc_engine.infer_unit), means
    nothing or disagrees with the unit the calc declares, for a target it binds."""
    from baler.single.calc_engine import output_unit

    try:
        rows = bind(app, d, cid)["bound"]
    except CalcError:
        return  # a filter that reads nothing yet: the engine says why per target
    for row in rows:
        if not row["problems"]:
            unit, problem = output_unit(d, row)
            if problem:
                raise CalcError(f"unit: {problem} (for {row['dis']})")
            no_sum(d, unit, f" for {row['dis']}", row)


def _same_as_current(app, cid: int | None, d: dict) -> bool:
    if cid is None:
        return False
    with app.pool.connection() as conn:
        cur = conn.execute("SELECT v.definition FROM calcs c JOIN calc_versions v ON v.calc_id = c.id AND "
                           "v.version = c.version WHERE c.id = ?", (cid,)).fetchone()
    return bool(cur) and json.loads(cur[0]) == d


def _kpi_at_save(app, d: dict, cid: int | None, rollback: int | None) -> None:
    """What a KPI's save decides with the other calcs in view (#412). A percentage KPI that doesn't say whether it
    is bounded: a new one is stored bounded (0 to 100: a figure outside is not shown), and a new version keeps what
    the one before it said; one that says nothing is bounded all the same (kpi_rollup.rule: absent is bounded). And
    a weight that names a KPI there isn't is refused here, not left to give no figure later."""
    k = d["kpi"]
    if "bounded" not in k and kpi_rollup.percent(d.get("unit")):
        prev = ((get(app, cid) or {}).get("definition") or {}).get("kpi") if cid is not None else None
        if prev is None:
            k["bounded"] = True
        elif "bounded" in prev:
            k["bounded"] = prev["bounded"]
    w = kpi_rollup.weight_kpi(k)
    if w and rollback is None:
        from baler.single import kpis

        with app.pool.connection() as conn:
            known = conn.execute("SELECT 1 FROM calcs WHERE name = ? AND shape = 'kpi'", (w,)).fetchone()
        if not known and w not in kpis.names(app):
            raise CalcError(f"kpi: weight names the KPI {w!r}, and there is no KPI of that name. Choose one there is "
                            f"({', '.join(n for n in kpis.names(app) if n != d['name']) or 'none yet: save it first'})")


def save(app, req: dict, who: str, _rollback_of: int | None = None) -> dict:
    """Save a calc (new, or a new version of `req["id"]`). A calc with nothing computed yet takes the new
    version at once; one with stored outputs gets it as pending (applied in step 3, after a diff)."""
    d = parse(req)
    cid = calc_id_field(req)
    if d["shape"] == "kpi":
        _kpi_at_save(app, d, cid, _rollback_of)
    if d["shape"] != "periods":  # a rule's code: its own lookback is its reach, its result true/false
        _check_units(app, d, cid)
    from baler.single.calc_engine import check_reach

    if d["shape"] != "periods":
        check_reach(d)
    sample, unsampled = None, None
    if _rollback_of is None and not _same_as_current(app, cid, d):  # QA A8: found at save, not when staged
        from baler.single.calc_engine import dry_run

        try:
            sample = dry_run(app, d, cid)
        except SampleFailed as exc:
            # the way out, as accept's: an admin saves anyway with override and a reason; it waits to be
            # accepted (a new calc: saved switched off), audited with what the sample said
            why = req.get("reason")
            if req.get("override") is not True or not isinstance(why, str) or not why.strip():
                raise
            unsampled = {"tried": exc.tried, "reason": why.strip()[:500]}
    now = time.time()
    with app.pool.connection() as conn, conn.transaction():
        if cid is not None:
            row = conn.execute("SELECT version FROM calcs WHERE id = ?", (cid,)).fetchone()
            if not row:
                raise NotFound(f"no calc {cid}")
            cur = conn.execute("SELECT definition FROM calc_versions WHERE calc_id = ? AND version = ?",
                               (cid, row[0])).fetchone()
            old_d = json.loads(cur[0]) if cur else None
            if cur and old_d == d:  # the same definition again (a job saving it each run): no version
                return {"id": cid, "version": row[0], "state": "unchanged"}
            from baler.single import calc_versions

            part = calc_versions.accepting(conn, cid)
            if part:  # its targets are of two versions: a new one is saved once that is finished or undone
                raise CalcError(calc_versions.held_says(part[0]) + "; then save")
        check_cycle(conn, cid, d)
        if cid is None:
            # never a deleted calc's id: its output points and their history are still named by it
            cid = conn.execute("INSERT INTO calcs (id, name, shape, version, enabled, created_at, created_by) "
                               "VALUES ((SELECT max(x) + 1 FROM (SELECT coalesce(max(id), 0) AS x FROM calcs UNION ALL "
                               "SELECT coalesce(max(id), 0) FROM calc_trash)), ?, ?, 1, 1, ?, ?) RETURNING id",
                               (d["name"], d["shape"], now, who)).fetchone()[0]
            v, state, old_d = 1, "current", None
            if unsampled:  # nothing to stage beside: off until a person switches it on
                conn.execute("UPDATE calcs SET enabled = 0 WHERE id = ?", (cid,))
        else:
            v = conn.execute("SELECT max(version) FROM calc_versions WHERE calc_id = ?", (cid,)).fetchone()[0] + 1
            # values stored: its spans, or a run that wrote some (#619: a calc whose spans were cleared to compute it
            # again, energy.recompute_days, still has its values; an edit waits to be accepted as any other)
            stored = conn.execute("SELECT 1 FROM calc_spans WHERE calc_id = ? UNION ALL SELECT 1 FROM calc_runs "
                                  "WHERE calc_id = ? AND rows > 0 LIMIT 1", (cid, cid)).fetchone()
            state = "pending" if stored or unsampled else "current"
            if state == "pending":
                same = check_pending(conn, cid, req.get("replace") is True, d)
                if same:
                    return same
        conn.execute("INSERT INTO calc_versions (calc_id, version, definition, state, saved_by, saved_at, note) "
                     "VALUES (?, ?, ?, ?, ?, ?, ?)", (cid, v, json.dumps(d), state, who, now, text_field(req, "note", strip=False)))
        if state == "pending":  # computed beside the live one, then accepted or rejected (calc_versions)
            from baler.single.calc_versions import open_pending

            open_pending(conn, cid, v, str(req.get("note") or "") or None, auto_accept=False, who=who)  # nothing goes live unaccepted
        before, after = _changed(old_d, d)
        only_settings = old_d is not None and set(after) <= set(SETTINGS)
        audit_calc(conn, cid, "setting-changed" if only_settings else "version-created", who,
                   {"state": state, **({"rollback_of": _rollback_of} if _rollback_of else {})}, version=v,
                   before=before if old_d is not None else None, after=after, reason=str(req.get("note") or "") or None)
        if unsampled:
            audit_calc(conn, cid, "saved-over-sample", who, {"sample": unsampled["tried"], "state": state,
                                                             "switched_off": old_d is None},
                       version=v, before=None, after=None, reason=unsampled["reason"])
        if state == "current":
            conn.execute("UPDATE calc_versions SET state = 'superseded' WHERE calc_id = ? AND version < ? "
                         "AND state = 'current'", (cid, v))
            conn.execute("UPDATE calcs SET version = ?, name = ?, shape = ?, failures = 0, last_error = NULL, "
                         "wake = wake + 1 WHERE id = ?",
                         (v, d["name"], d["shape"], cid))
        off = not conn.execute("SELECT enabled FROM calcs WHERE id = ?", (cid,)).fetchone()[0]
    out = {"id": cid, "version": v, "state": state, **({"sample": sample} if sample else {}),
           **({"sample_failed": unsampled["tried"]} if unsampled else {})}
    if off:
        out["note"] = f"calc {cid} is switched off: POST /calcs/{cid}/switch {{\"on\": true}} switches it on"
    if state == "current" and d["shape"] != "periods":
        from baler.single.calc_engine import test_cost

        try:
            cost = test_cost(app, cid, d)
        except CalcError:
            cost = None
        if cost:
            out["cost"] = cost
    return out


def get(app, cid: int) -> dict | None:
    from baler.single.findings import site_tz

    tz = site_tz(app, None)  # the zone the pages show times in (#407)
    with app.pool.connection() as conn:
        row = conn.execute("SELECT id, name, shape, version, enabled, created_at, created_by, cost FROM calcs WHERE id = ?",
                           (cid,)).fetchone()
        if not row:
            return None
        cost_json = row[7]
        vs = conn.execute("SELECT version, state, saved_by, saved_at, note, definition FROM calc_versions "
                          "WHERE calc_id = ? ORDER BY version", (cid,)).fetchall()
        from baler.single import calc_failed

        health = calc_failed.health(conn, cid)
        from baler.single import calc_status

        status = calc_status.state(conn, cid, tz=tz)
    ost = outputs_state(app)
    why = ost.get("unfit", {}).get(cid)
    # an output computed without a mixed point its filter or `all` matched (Baler#414): which one; and a target
    # computing again because it read one, with why
    without = [f"{u}: computed without {', '.join(w)}" for u, w in sorted((ost.get("without") or {}).items())
               if calc_of(u) == cid]
    again = [shared_says(app, u) for u, r in sorted(state(app)["recomputing"].items()) if r["calc_id"] == cid]
    if why and status["state"] in ("ok", "slow", "waiting", "behind", "degraded"):
        # every pass "ran", over nothing: never "ok; last computed <now>" beside a figure that no longer moves
        status = {**status, "state": "failing", "says": why}
    cur = next(json.loads(v[5]) for v in vs if v[0] == row[3])
    from baler.single.calc_engine import lag, reach_of

    reach = reach_of(cur)
    return {"id": row[0], "name": row[1], "shape": row[2], "version": row[3], "enabled": bool(row[4]),
            "created_at": row[5], "created_by": row[6], "definition": cur, "health": health, "status": status,
            "reach": {**{k: reach.get(k) for k in ("ms", "cal", "unbounded", "whole", "declared", "on_trust", "says")},
                      "uncertain": reach["derived"]["uncertain"]},
            "checks": _checks(app, cid),
            "cost": json.loads(cost_json) if cost_json else None,
            "lag": lag(app, cid, cur, tz),
            "not_trusted": untrusted(cur), "without": without, "recomputing": again,
            "versions": [{"version": v[0], "state": v[1], "saved_by": v[2], "saved_at": v[3], "note": v[4]} for v in vs]}


def _checks(app, cid: int) -> list[dict]:
    """The calc's last reach checks (calc_engine.check_target), newest first."""
    cols = ("target", "at", "auto", "compared", "differences", "first_ms", "last_ms", "max_diff", "repaired", "error")
    with app.pool.connection() as conn:
        rows = conn.execute(f"SELECT {', '.join(cols)} FROM calc_checks WHERE calc_id = ? ORDER BY id DESC LIMIT 5",
                            (cid,)).fetchall()
    return [dict(zip(cols, r)) for r in rows]


def to_target_uri(app, c: dict, cid: int, target: str) -> str | None:
    """The target a `target=` names (its uri, its output's, or the last part of its id), or None."""
    t = target.lstrip("@").strip()
    bound = bind(app, c["definition"], cid)["bound"]
    got = [r for r in bound if t in (r["target"], r["output"])] or [
        r for r in bound if r["target"].endswith(("/" + t, ":" + t))]
    return got[0]["target"] if len(got) == 1 else None


def limit_calc(c: dict, sc) -> dict:
    """A calc as a site-limited caller sees it: its reach checks and failed spans on their targets only, and no
    error text (it may name any target)."""
    out = dict(c)
    if "checks" in out:
        out["checks"] = [x for x in out["checks"] if sc.allows(x.get("target"))]
    h = out.get("health") or {}
    out["health"] = {**{k: h.get(k) for k in ("state", "failures_in_a_row", "not_judged_steps", "not_judged_spans",
                                              "no_data_steps") if k in h},
                     "spans": [{k: v for k, v in x.items() if k != "error"} for x in h.get("spans") or []
                               if sc.allows(x.get("target"))]}
    if isinstance(out.get("status"), dict):
        out["status"] = {k: out["status"].get(k) for k in ("state", "last_ok")}
    return out


def untracked(app, sc=None) -> list[dict]:
    """Derived points a script wrote as a Series (derive_once, or derive/kpi before calcs): they don't follow
    their inputs. Each with its owner, whether it is a KPI, and when it was last written. A mixed one (mixed: more
    than one record wrote its one history, so it is in no total) has `shared_by`, its writers; `shared_count`, how
    many; `shared_says`, why; `shared_acknowledged`, whether an admin has looked at it. For a site-limited caller (`sc`) shared_by holds only the writers in their sites and
    the words name no other (shared_says)."""
    from baler import haystack_api as ha
    from baler.single import access

    out = []
    now = shared(app)
    st = state(app)
    for p in app.backend.read_filter("derived and point", None):
        owner = p.get("equipRef") if p.get("equipRef") is not None else p.get("siteRef")
        with app.pool.connection() as conn:
            last = conn.execute("SELECT last_ts FROM points WHERE uri = ?", (_uri(p),)).fetchone()
        out.append({"id": str(p["id"].id), "dis": p.get("dis"), "owner": str(owner.id) if owner is not None else None,
                    "kpi": p.get("kpi") is not None, "snapshot": p.get("snapshot") is not None,
                    "snapshotAt": p.get("snapshotAt"), "last_ts": last[0] if last else None})
        cau = st["suspected"].get(_uri(p)) or st["decided"].get(_uri(p))
        if cau:  # written under two names before Baler#414: an admin says whether it was one series
            out[-1].update(names=cau["names"], caution=caution(app, _uri(p)),
                           decided={"series": "one", "at": cau["acknowledged_at"], "reason": cau["reason"],
                                    **({} if access.limited(sc) else {"by": cau["acknowledged_by"]})}
                           if cau["state"] == "one series" else None)
        sh = now.get(_uri(p))
        if sh:
            ack = sh["acknowledged"]
            out[-1].update(shared_by=[ha.uri_to_ref(o) for o in sh["owners"] if not access.limited(sc) or sc.allows(o)],
                           shared_count=len(sh["owners"]), shared_says=shared_says(app, _uri(p), sc),
                           # looked at by an admin: no longer needing attention, still in no total
                           shared_acknowledged={"at": ack["at"], "reason": ack["reason"],
                                                **({} if access.limited(sc) else {"by": ack["by"]})} if ack else None)
            if said_two(st["mixed"].get(_uri(p))):  # an admin said two series: they may say one after all
                out[-1]["said_two"] = True
    return sorted(out, key=lambda r: (str(r["dis"]), str(r["owner"])))


def all_calcs(app) -> list[dict]:
    with app.pool.connection() as conn:
        ids = [r[0] for r in conn.execute("SELECT id FROM calcs ORDER BY id")]
    return [get(app, i) for i in ids]


KEEP_DELETED_S = 7 * 86400  # a deleted calc can be restored for this long; then its staged values go
_TRASHED = ("calc_versions", "calc_spans", "calc_params", "calc_runs", "calc_checks", "calc_stage", "calc_failed",
            "calc_unchecked")


# A calc's one audit trail (QA A10/B8). Every change to what a calc computes or keeps is a row: who, when,
# the version, before, after and the reason. Actions: version-created, setting-changed, accept,
# accept-override, reject, rollback, delete, restore, purge, override-set, override-cleared,
# override-unchanged, switched-off, enabled, disabled, judge-again.
SETTINGS = ("step", "lag_s", "lookback_min", "history_days", "severity", "cost_per_hour", "refresh_s", "lookback_s",
            "unit", "kind", "kpi", "rollup")


def _j(v):
    return None if v is None else json.dumps(v, default=str)


def audit_calc(conn, cid: int, action: str, who: str | None, detail=None, *, version: int | None = None,
               before=None, after=None, reason: str | None = None) -> None:
    conn.execute("INSERT INTO calc_audit (ts, calc_id, action, who, detail, version, before, after, reason) "
                 "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                 (time.time(), cid, action, who, _j(detail), version, _j(before), _j(after),
                  str(reason).strip() or None if reason is not None else None))


def audit_calc_now(app, cid: int, action: str, who: str | None, detail=None, **kw) -> None:
    with app.pool.connection() as conn:
        audit_calc(conn, cid, action, who, detail, **kw)


def calc_audit(app, cid: int | None = None, limit: int = 200) -> list[dict]:
    q, args = "SELECT ts, calc_id, action, who, detail, version, before, after, reason FROM calc_audit", ()
    if cid is not None:
        q, args = q + " WHERE calc_id = ?", (cid,)
    with app.pool.connection() as conn:
        rows = conn.execute(q + " ORDER BY id DESC LIMIT ?", (*args, limit)).fetchall()
    load = lambda x: json.loads(x) if x else None
    return [{"ts": t, "calc": c, "action": a, "who": w, "version": v, "before": load(b), "after": load(af),
             "reason": why, "detail": load(d)} for t, c, a, w, d, v, b, af, why in rows]


CODE_KEYS = ("expr", "params")  # what viewers don't read: the expression (a rule's code) and its parameters


def _hidden(side):
    """One side of an audit row for a viewer: the keys that changed are kept, their code and parameters are not."""
    if not isinstance(side, dict):
        return side
    return {k: ("(hidden from viewers)" if k in CODE_KEYS else v) for k, v in side.items()}


def _changed(old: dict | None, new: dict) -> tuple[dict, dict]:
    """The top-level keys of a definition that differ: (before, after)."""
    old = old or {}
    keys = sorted(k for k in set(old) | set(new) if old.get(k) != new.get(k))
    return {k: old.get(k) for k in keys}, {k: new.get(k) for k in keys}


def dependents(app, cid: int) -> list[str]:
    """What reads this calc, in words: other calcs, dashboard KPI tiles that read its KPI by name, and
    chart and table tiles whose filter finds one of its output points."""
    from baler.single import dashboards

    with app.pool.connection() as conn:
        every = _all(conn)
    me = every.get(cid)
    if me is None:
        return []
    out = [f"calc {c} ({d['name']}) reads it" for c, d in every.items() if c != cid and cid in _deps(d)]
    for dash in dashboards.dashboards(app):
        for t in dash["tiles"]:
            hit = False
            if t.get("type") == "kpi":
                hit = me["shape"] == "kpi" and t.get("name") == me["name"]
            elif t.get("type") in ("chart", "table") and t.get("filter"):
                try:
                    recs = app.backend.read_filter(t["filter"], 5000)
                except Exception:  # noqa: BLE001 - a tile's filter that no longer parses reads nothing
                    recs = []
                hit = any(_number(r.get("calcId")) == cid for r in recs)
            if hit:
                out.append(f'dashboard "{dash["name"]}" tile "{t.get("title") or t.get("type")}" shows it')
    return out


def _number(v):
    v = getattr(v, "val", v)
    try:
        return int(v) if v is not None else None
    except (TypeError, ValueError):
        return None


def delete(app, cid: int, who: str | None = None, force: bool = False, reason: str | None = None) -> bool:
    """Delete a calc, recoverably: refused while something reads it (unless forced, and then what read it
    is kept in the record); its definition, versions, parameters and staged values are kept for
    KEEP_DELETED_S and restore() brings them back; its output points and their history are never
    touched. Its id is never given to another calc. Refused while an accept of it is stopped part way (its
    targets are of two versions): finished or undone first."""
    from baler.single import calc_versions

    with app.pool.connection() as conn:
        part = calc_versions.accepting(conn, cid)
    if part:
        raise CalcError(calc_versions.held_says(part[0]) + "; then delete")
    deps = dependents(app, cid)
    readers = [d for d in deps if d.startswith("calc ")]
    if readers:  # a calc that reads a missing one can't run at all: never forced
        raise CalcError("other calcs read this one, change them first: " + "; ".join(readers))
    if deps and not force:
        raise CalcError("in use: " + "; ".join(deps) + ". Delete with force=true to delete it anyway")
    with app.pool.connection() as conn, conn.transaction():
        row = conn.execute("SELECT * FROM calcs WHERE id = ?", (cid,))
        cols = [c[0] for c in row.description]
        row = row.fetchone()
        if row is None:
            return False
        if calc_versions.accepting(conn, cid):  # stopped part way meanwhile
            raise CalcError(calc_versions.held_says(calc_versions.accepting(conn, cid)[0]) + "; then delete")
        kept = {"calcs": [cols, [list(row)]]}
        for t in _TRASHED:
            cur = conn.execute(f"SELECT * FROM {t} WHERE calc_id = ?", (cid,))
            kept[t] = [[c[0] for c in cur.description], [list(r) for r in cur.fetchall()]]
            conn.execute(f"DELETE FROM {t} WHERE calc_id = ?", (cid,))
        rules = [r[0] for r in conn.execute("SELECT id FROM rules WHERE calc_id = ?", (cid,))]
        kept["rules"] = rules
        conn.execute("UPDATE rules SET calc_id = NULL WHERE calc_id = ?", (cid,))  # a moved rule: back to the loop
        conn.execute("DELETE FROM calcs WHERE id = ?", (cid,))
        conn.execute("INSERT OR REPLACE INTO calc_trash (id, name, deleted_at, deleted_by, reason, forced, rows) "
                     "VALUES (?, ?, ?, ?, ?, ?, ?)", (cid, row[cols.index("name")], time.time(), who, reason,
                                                      json.dumps(deps) if deps else None, json.dumps(kept)))
        audit_calc(conn, cid, "delete", who, {"forced_past": deps or None, "rules_moved_back": rules},
                   version=row[cols.index("version")], before={"name": row[cols.index("name")]}, after=None, reason=reason)
    return True


def removal(app, cid: int) -> dict:
    """What deleting calc `cid` takes with it, in words, for the box that asks first: what is kept and for how long,
    what stays, and what reads it (a calc that reads it blocks the delete; a dashboard tile is shown without it)."""
    from baler.single import calc_versions

    c = get(app, cid)
    if c is None:
        raise NotFound(f"no calc {cid}")
    deps = dependents(app, cid)
    readers = [d for d in deps if d.startswith("calc ")]
    with app.pool.connection() as conn:
        part = calc_versions.accepting(conn, cid)
        moved = conn.execute("SELECT count(*) FROM rules WHERE calc_id = ?", (cid,)).fetchone()[0]
    days = KEEP_DELETED_S // 86400
    n = len(c["versions"])
    says = [(f"Its {n} version{'s' if n != 1 else ''}, its settings, its run records and the values waiting to be "
             f"accepted are put aside for {days} days, then removed. An administrator can bring it back until then."),
            "The points it wrote and the values already in them stay where they are; nothing new is worked out for them."]
    if c["shape"] == "periods":
        says.append("The fault periods it found stay in the fault history." + (
            " The rule it took over goes back to the Alarms page." if moved else ""))
    if deps and not readers:
        says.append("It is used in: " + "; ".join(deps) + ". Those places lose it.")
    blocked = ("other calcs read this one, change them first: " + "; ".join(readers)) if readers else (
        calc_versions.held_says(part[0]) + "; then delete" if part else None)
    return {"id": cid, "name": c["name"], "shape": c["shape"], "enabled": c["enabled"], "versions": n,
            "kept_days": days, "used_by": deps, "says": says, "blocked": blocked}


def deleted(app) -> list[dict]:
    purge(app)
    with app.pool.connection() as conn:
        rows = conn.execute("SELECT id, name, deleted_at, deleted_by, reason, forced FROM calc_trash "
                            "WHERE purged_at IS NULL ORDER BY deleted_at DESC").fetchall()
    return [{"id": i, "name": n, "deleted_at": at, "deleted_by": by, "reason": why,
             "forced_past": json.loads(f) if f else None, "restorable_until": at + KEEP_DELETED_S}
            for i, n, at, by, why, f in rows]


def switch(app, cid: int, on: bool, who: str, reason: str | None = None) -> dict:
    """A person switches a calc on or off (the engine switches off a calc that keeps failing). On: its count of
    failures in a row and its last error start again. Audited, before and after."""
    with app.pool.connection() as conn, conn.transaction():
        row = conn.execute("SELECT enabled FROM calcs WHERE id = ?", (cid,)).fetchone()
        if row is None:
            raise NotFound(f"no calc {cid}")
        if bool(row[0]) != on:
            conn.execute("UPDATE calcs SET enabled = ?, wake = wake + 1" + (", failures = 0, last_error = NULL" if on
                                                                            else "") + " WHERE id = ?", (int(on), cid))
            audit_calc(conn, cid, "switched-on" if on else "switched-off", who, None, before={"enabled": bool(row[0])},
                       after={"enabled": on}, reason=reason)
    return get(app, cid)


def _restored_energy(conn, cid: int) -> None:
    """A restored calc of a site's daily energy is computed again in full (#619): its kept spans may have been cut
    on the meter points' clock before #614 (energy.recompute_days sees only live calcs), and the engine would add
    days cut on the site's after them. As recompute_days: its spans go, and what its versions staged or kept is
    staged again. In the caller's transaction."""
    from baler.single import calc_versions

    vs = [v for v, d in conn.execute("SELECT version, definition FROM calc_versions WHERE calc_id = ?", (cid,))
          if any(isinstance(x, dict) and "energy" in x for x in (json.loads(d).get("inputs") or {}).values())]
    if not vs:
        return
    targets = [t for (t,) in conn.execute("SELECT DISTINCT target FROM calc_spans WHERE calc_id = ?", (cid,))]
    conn.execute("DELETE FROM calc_spans WHERE calc_id = ?", (cid,))
    if targets:
        calc_versions.stage_again(conn, cid, "restored: energy days are cut on the site's clock (#614): computed "
                                  "again", targets, "", tuple(vs))


def restore(app, cid: int, who: str | None = None, reason: str | None = None) -> dict:
    """A deleted calc back as it was: its versions, parameters, spans and staged values, and its runs, checks and
    spans not judged under their own ids, which no other record has been given since (#426). A calc deleted before
    that (its records' ids may be another calc's now): each table where one is taken gets its rows back under new
    ids, in their order, and the audit says which; nothing refers to those ids but the calc's own judge-again audit
    rows. Rules it had taken over stay in the rule loop: move them again (POST /rules/to-calcs) if wanted."""
    from baler.single.db import CALC_RECORDS

    purge(app)
    with app.pool.connection() as conn, conn.transaction():
        r = conn.execute("SELECT rows FROM calc_trash WHERE id = ? AND purged_at IS NULL", (cid,)).fetchone()
        if r is None:
            raise NotFound(f"no deleted calc {cid} to restore (kept {KEEP_DELETED_S // 86400} days)")
        kept, new_ids = json.loads(r[0]), {}
        for t in ("calcs", *_TRASHED):
            cols, rows = kept.get(t) or ([], [])  # a table added since it was deleted: nothing kept for it
            have = {r[1] for r in conn.execute(f"PRAGMA table_info({t})").fetchall()}  # t: from the fixed set
            if any(c not in have for c in cols):  # the kept column names are data: only the table's own go in
                raise CalcError(f"deleted calc {cid}: its kept {t} rows name columns the table doesn't have")
            if t in CALC_RECORDS and "id" in cols:
                i = cols.index("id")
                if any(conn.execute(f"SELECT 1 FROM {t} WHERE id = ?", (row[i],)).fetchone() for row in rows):
                    rows = [row[:i] + row[i + 1:] for row in sorted(rows, key=lambda row: row[i])]
                    cols, new_ids[t] = cols[:i] + cols[i + 1:], len(rows)
            for row in rows:
                conn.execute(f"INSERT INTO {t} ({', '.join(cols)}) VALUES ({', '.join('?' * len(cols))})", row)
        conn.execute("DELETE FROM calc_trash WHERE id = ?", (cid,))
        _restored_energy(conn, cid)
        audit_calc(conn, cid, "restore", who, {"new_ids": new_ids} if new_ids else None, before=None,
                   after={"name": kept["calcs"][1][0][kept["calcs"][0].index("name")]}, reason=reason)
    return get(app, cid)


def purge(app, now: float | None = None) -> list[int]:
    """Deleted calcs past KEEP_DELETED_S: their staged values go, and a tombstone keeps the id taken."""
    from baler.single.calc_versions import _drop

    cut = (now or time.time()) - KEEP_DELETED_S
    with app.pool.connection() as conn, conn.transaction():
        ids = [r[0] for r in conn.execute("SELECT id FROM calc_trash WHERE purged_at IS NULL AND deleted_at < ?", (cut,))]
        for cid in ids:
            kept = json.loads(conn.execute("SELECT rows FROM calc_trash WHERE id = ?", (cid,)).fetchone()[0])
            cols, rows = kept["calc_stage"]
            for row in rows:
                _drop(conn, cid, row[cols.index("version")])
            conn.execute("UPDATE calc_trash SET rows = NULL, purged_at = ? WHERE id = ?", (time.time(), cid))
            audit_calc(conn, cid, "purge", None)
    return ids


def _when(s) -> int | None:
    """Epoch ms from an ISO time (a date: its UTC midnight; no zone: UTC) or a number of ms; None if neither."""
    s = str(s or "").strip()
    if not s:
        return None
    if re.fullmatch(r"\d{1,15}", s):
        return int(s)
    try:
        t = datetime.fromisoformat(s.replace("Z", "+00:00"))
    except ValueError:
        return None
    if t.tzinfo is None:
        t = t.replace(tzinfo=timezone.utc)
    try:
        return int(t.timestamp() * 1000)
    except (OverflowError, OSError, ValueError):
        return None


def _num(s) -> int | None:
    """A path or query number (a calc id, a version): ASCII digits, within SQLite's integers, or None."""
    s = str(s)  # one spelling per number: "054" names nothing (QA4: it deleted calc 54)
    return int(s) if s.isascii() and s.isdigit() and len(s) <= 15 and (s == "0" or s[0] != "0") else None


def register(app) -> None:
    from baler.single import access
    from baler.single.app import json_body, require, require_code, send_json

    def redact(c: dict, claims: dict) -> dict:
        from baler.single import calc_library

        c = {**c, "library": calc_library.matches(c, app)}  # a library calc: does it still equal its template
        if claims.get("role") != "viewer":
            return c
        d = {k: v for k, v in c["definition"].items() if k not in ("expr", "params")}
        return {**c, "definition": d}

    @app.route("GET", "/calcs")
    @app.route("GET", "/calcs/", "/calcs/(untracked|storage|deleted|audit|capacity|hints)", "/calcs/{n}",
                "/calcs/{n}/(versions|diff|params|params/audit|explain|quality|audit|runs|removal)",
                "/calcs/{n}/versions/{n}", "/calcs/{n}/versions/{n}/code")
    def get_calcs(h, app, path, query, body):
        claims = require(h, app)
        if not claims:
            return
        parts = path.rstrip("/").split("/")
        if len(parts) == 3 and parts[2] == "hints":  # the form's examples for each shape, each one runnable (#503)
            from baler.single import code_places

            send_json(h, 200, {"hints": code_places.HINTS, "test_days": TEST_DAYS,
                               "names": {s: code_places.names(p) for s, p in
                                         (("series", "series"), ("kpi", "series"), ("periods", "rule_frame"))}})
            return
        sc = access.scope(app, claims)
        if access.limited(sc):
            _limited_get(h, app, parts, query, claims, sc)
            return
        if len(parts) == 3 and parts[2] == "capacity":  # is the node full: passes that ran out of time
            from baler.single import calc_status

            send_json(h, 200, calc_status.capacity(app))
            return
        if len(parts) == 3 and parts[2] == "untracked":  # points a script wrote once: candidates to make calcs
            send_json(h, 200, untracked(app))
            return
        if len(parts) == 3 and parts[2] in ("deleted", "audit"):  # admins and operators: what was deleted, and by whom
            if claims.get("role") == "viewer":
                send_json(h, 403, {"error": "needs operator or admin"})
                return
            one = (query.get("calc") or [None])[0]
            if one is not None and _num(one) is None:
                send_json(h, 400, {"error": "calc=<a calc id>"})
                return
            send_json(h, 200, deleted(app) if parts[2] == "deleted" else calc_audit(app, _num(one) if one else None))
            return
        if len(parts) == 3 and parts[2] == "storage":  # what staging and kept values hold, all calcs
            from baler.single import calc_versions

            send_json(h, 200, calc_versions.storage(app))
            return
        if len(parts) == 3:
            c = get(app, int(parts[2])) if parts[2].isdigit() else None
            if c is None:
                send_json(h, 404, {"error": "no such calc"})
                return
            send_json(h, 200, redact(c, claims))
            return
        if len(parts) >= 4 and _num(parts[2]) is not None:
            _sub(h, app, _num(parts[2]), parts[3:], query, claims)
            return
        send_json(h, 200, [redact(c, claims) for c in all_calcs(app)])

    def _limited_get(h, app, parts, query, claims, sc):
        """A site-limited caller: a calc is shared, what it says about targets is per site. Its targets' rows are
        those of the caller's sites; error text (which may name any target) and the change trail are left out."""
        if len(parts) == 3 and parts[2] in ("capacity", "storage"):  # counts over the node, no records named
            from baler.single import calc_status, calc_versions

            send_json(h, 200, calc_status.capacity(app) if parts[2] == "capacity" else calc_versions.storage(app))
            return
        if len(parts) == 3 and parts[2] == "untracked":
            send_json(h, 200, [r for r in untracked(app, sc) if r["owner"] and sc.allows(r["owner"])])
            return
        if len(parts) == 3 and parts[2] in ("deleted", "audit"):  # the change trail of every calc and target
            send_json(h, 403, {"error": access.REFUSED_MESSAGE})
            return
        if len(parts) == 2:
            send_json(h, 200, [redact(limit_calc(c, sc), claims) for c in all_calcs(app)])
            return
        if len(parts) == 3:
            c = get(app, int(parts[2])) if parts[2].isdigit() else None
            if c is None:
                send_json(h, 404, {"error": "no such calc"})
                return
            send_json(h, 200, redact(limit_calc(c, sc), claims))
            return
        cid, rest = _num(parts[2]), parts[3:]
        if cid is None or rest not in (["explain"], ["quality"], ["params"], ["runs"]):
            send_json(h, 403, {"error": access.REFUSED_MESSAGE})  # deleted, audit, versions, diff: the whole trail
            return
        c = get(app, cid)
        if c is None:
            send_json(h, 404, {"error": "no such calc"})
            return
        if rest == ["params"] and claims.get("role") == "viewer":
            send_json(h, 403, {"error": "parameters are for operators and admins"})
            return
        if rest in (["runs"], ["params"]):
            if rest == ["runs"]:
                _sub(h, app, cid, rest, query, claims, sc)
                return
            from baler.single import calc_params

            tab = calc_params.table(app, cid)
            # an override at a site or on an equip of another site is left out, as that site's rows are; one for
            # the whole portfolio or an equip type holds no site (#467)
            # the whole portfolio or an equip type holds no site (#467). A site or equip override whose site
            # can't be worked out (its record deleted, or no siteRef) is left out: it fails closed
            rows = [r for r in tab["rows"] if sc.allows(r["target"])]
            send_json(h, 200, {**tab, "rows": rows, "sites": [s for s in tab["sites"] if sc.allows_site(s["id"])],
                               "overrides": [o for o in tab["overrides"] if o["scope"] in ("portfolio", "equipType")
                                             or (o["site"] is not None and sc.allows_site(o["site"]))],
                               "counts": {s: sum(1 for r in rows if r["status"] == s)
                                          for s in sorted({r["status"] for r in rows})}})
            return
        # explain and quality: of one target of the caller's sites (the only one, when the calc has just one there)
        target = (query.get("target") or [""])[0] or None
        period = (query.get("period") or [""])[0]
        if period and rest == ["explain"]:
            with app.pool.connection() as conn:
                row = conn.execute("SELECT point_uri FROM alarms WHERE id = ? AND calc_id = ?",
                                   (_num(period), cid)).fetchone() if _num(period) is not None else None
            if row is None or not sc.allows(row[0]):
                send_json(h, 404, {"error": "no such period"})
                return
        elif target is None:
            mine = [r for r in bind(app, c["definition"], cid)["bound"] if sc.allows(r["target"])]
            if len(mine) != 1:
                send_json(h, 400 if mine else 404, {"error": "target=: one of its targets" if mine
                                                    else "the calc has no targets you can see"})
                return
            target = mine[0]["target"]
        elif not sc.allows(to_target_uri(app, c, cid, target)):
            send_json(h, 404, {"error": f"no target {target!r}"})
            return
        q = {**query, "target": [target]} if target else query
        _sub(h, app, cid, rest, q, claims, sc)

    def _sub(h, app, cid, rest, query, claims, sc=None):
        """GET /calcs/<id>/versions[/<v>], /diff?version=<v>, /params (the tuning table), /params/audit."""
        from baler.single import calc_params, calc_versions

        c = get(app, cid)
        if c is None:
            send_json(h, 404, {"error": "no such calc"})
            return
        try:
            if rest == ["versions"]:
                out = []
                for v in c["versions"]:
                    st = calc_versions.stage_row(app, cid, v["version"])
                    out.append({**v, "stage": st, "progress": calc_versions.progress(app, cid, v["version"])
                                if st and st["kind"] == "pending" and st["state"] in ("staging", "ready") else None})
                send_json(h, 200, out)
            elif rest == ["removal"]:  # the box before a delete: what goes with the calc
                if claims.get("role") != "admin":
                    send_json(h, 403, {"error": "deleting is for admins"})
                    return
                send_json(h, 200, removal(app, cid))
            elif len(rest) == 3 and rest[0] == "versions" and rest[2] == "code" and _num(rest[1]) is not None:
                ids = {x["version"] for x in c["versions"]}
                v = _num(rest[1])
                against = _num((query.get("against") or [""])[0])
                if (query.get("against") or [""])[0] and against is None:
                    send_json(h, 400, {"error": "against=<another version>"})
                    return
                if claims.get("role") == "viewer":  # viewers read outputs, not code
                    send_json(h, 403, {"error": "code is for operators and admins"})
                    return
                if v not in ids or (against is not None and against not in ids):
                    send_json(h, 404, {"error": f"calc {cid} has no version {against if v in ids else v}"})
                    return
                send_json(h, 200, calc_versions.version_code(app, cid, v, against))
            elif len(rest) == 2 and rest[0] == "versions" and _num(rest[1]) is not None:
                if _num(rest[1]) not in {x["version"] for x in c["versions"]}:
                    send_json(h, 404, {"error": f"calc {cid} has no version {_num(rest[1])}"})
                    return
                send_json(h, 200, calc_versions.progress(app, cid, _num(rest[1])))
            elif rest == ["diff"]:
                v = _num((query.get("version") or [""])[0])
                if v is None:
                    send_json(h, 400, {"error": "diff?version=<the pending version>"})
                    return
                if v not in {x["version"] for x in c["versions"]}:
                    send_json(h, 404, {"error": f"calc {cid} has no version {v}"})
                    return
                if claims.get("role") == "viewer":
                    send_json(h, 403, {"error": "a diff is for operators and admins"})
                    return
                send_json(h, 200, calc_versions.diff(app, cid, v))
            elif rest[0] == "params" and claims.get("role") == "viewer":  # as a calc's params are hidden from them
                send_json(h, 403, {"error": "parameters are for operators and admins"})
            elif rest == ["params"]:
                send_json(h, 200, calc_params.table(app, cid))
            elif rest == ["params", "audit"]:
                send_json(h, 200, calc_params.audit(app, cid))
            elif rest == ["explain"]:
                from baler.single import calc_explain

                period = (query.get("period") or [""])[0]
                if period:
                    if _num(period) is None:
                        send_json(h, 400, {"error": "period=<a period's id>"})
                        return
                    out = calc_explain.explain_period(app, cid, _num(period))
                else:
                    at = _when((query.get("at") or query.get("day") or [""])[0])
                    if not (query.get("at") or query.get("day")) and query.get("zone"):
                        # which zone the time will be read in, asked before one is typed (#607)
                        send_json(h, 200, calc_explain.zone(app, cid, (query.get("target") or [""])[0] or None))
                        return
                    if at is None:
                        send_json(h, 400, {"error": "explain?target=&at=<ISO time or epoch ms> (or period=<id>)"})
                        return
                    out = calc_explain.explain(app, cid, (query.get("target") or [""])[0] or None, at)
                if sc is not None and not sc.allows(out.get("target")):
                    send_json(h, 404, {"error": "no such target"})
                    return
                if claims.get("role") == "viewer":  # viewers read outputs, not expressions or parameters
                    out["calc"].pop("expr", None)
                    for k in ("params", "steps"):
                        out.pop(k, None)
                send_json(h, 200, out)
            elif rest == ["quality"]:
                from baler.single import calc_explain

                now = int(time.time() * 1000)
                given = {k: (query.get(k) or [""])[0] for k in ("start", "end")}
                bad = [k for k, x in given.items() if x and _when(x) is None]
                if bad:  # "abc" was quietly the last 7 days
                    send_json(h, 400, {"error": f"{', '.join(bad)}: an ISO time or epoch ms (or leave it out)"})
                    return
                a = _when(given["start"]) or now - 7 * 86_400_000
                b = _when(given["end"]) or now
                if b <= a:
                    send_json(h, 400, {"error": "start before end"})
                    return
                out = calc_explain.quality(app, cid, (query.get("target") or [""])[0] or None, a, b)
                if sc is not None:
                    out = {**out, "targets": [t for t in out.get("targets") or [] if sc.allows(t["target"])],
                           "not_judged": [x for x in out.get("not_judged") or [] if sc.allows(x.get("target"))],
                           "health": limit_calc({"health": out.get("health") or {}}, sc)["health"]}
                send_json(h, 200, out)
            elif rest == ["audit"]:  # viewers: who, when and what changed, not the expression or parameters
                rows = calc_audit(app, cid)
                if claims.get("role") == "viewer":
                    rows = [{**r, **{k: _hidden(r[k]) for k in ("before", "after")}} for r in rows]
                send_json(h, 200, rows)
            elif rest == ["runs"]:  # the last runs: when, how long, rows, and the error in words
                cols = ("started_at", "version", "seconds", "targets", "rows", "ok", "error", "catchup")
                with app.pool.connection() as conn:
                    rows = conn.execute(f"SELECT {', '.join(cols)} FROM calc_runs WHERE calc_id = ? ORDER BY id DESC "
                                        "LIMIT 50", (cid,)).fetchall()
                out = [dict(zip(cols, r)) | {"ok": bool(r[5]), "catchup": bool(r[7])} for r in rows]
                if access.limited(sc):  # the error names each failing target, any site's; the count is install-wide
                    out = [{**r, "error": None if r["ok"] else "failed", "targets": None, "rows": None} for r in out]
                send_json(h, 200, out)
            else:
                send_json(h, 404, {"error": "no such route"})
        except NotFound as exc:
            send_json(h, 404, {"error": str(exc)})
        except CalcError as exc:
            send_json(h, 400, {"error": str(exc)})
        except calc_versions.VersionError as exc:  # the version is there, not in the state asked for (nothing staged)
            send_json(h, 409, {"error": str(exc)})

    @app.route("POST", "/calcs")
    @app.route("POST", "/calcs/", "/calcs/bind", "/calcs/test", "/calcs/{n}/(check|params|judge-again|switch)", "/calcs/deleted/{n}/restore", "/calcs/{n}/versions/{n}/(accept|reject|rollback)")
    def post_calc(h, app, path, query, body):
        # saving an expression (a new calc or version, a restore, accepting or rolling back a version) is code:
        # admin and the code grant, and so is testing one, code that is not saved (#611). Parameters, checks and
        # switching on or off stay with admins.
        p = path.rstrip("/")
        saves_code = p == "/calcs" or p.startswith("/calcs/deleted/") or "/versions/" in p
        claims = require_code(h, app, testing=p == "/calcs/test") if saves_code or p == "/calcs/test" \
            else require(h, app, "admin")
        if not claims:
            return
        req = json_body(h)
        if not isinstance(req, dict):
            send_json(h, 400, {"error": "send a calc as a JSON object"})
            return
        try:
            if path.rstrip("/") == "/calcs/bind":  # what it would apply to, nothing stored
                d = parse(req)
                bid = calc_id_field(req)
                if bid is not None and get(app, bid) is None:
                    raise NotFound(f"no calc {bid}")
                send_json(h, 200, bind(app, d, bid))
                return
            if path.rstrip("/") == "/calcs/test":  # the expression over a few days of one target: stored nowhere
                from baler.single.calc_engine import test_run

                d = parse(req)
                bid = calc_id_field(req)
                if bid is not None and get(app, bid) is None:
                    raise NotFound(f"no calc {bid}")
                days = req.get("days", 1)
                most = TEST_DAYS.get(d["shape"], 7)
                if not number_ok(days, 0.04, most):
                    raise CalcError(f"Test over: a number of days, {most} at most for this shape")
                from baler.single import script

                with script.testing():  # a test writes nothing, whatever its code asks (#611)
                    answer = test_run(app, d, bid, text_field(req, "target") or None, days)
                send_json(h, 200, answer)
                return
            parts = path.rstrip("/").split("/")
            from baler.single.edit import (
                _who as who_is,  # a key by its name, never its id
            )
            who = who_is(app, claims) or claims["sub"]
            if len(parts) == 5 and parts[2] == "deleted":  # /calcs/deleted/<n>/restore
                send_json(h, 200, restore(app, _num(parts[3]), who, site_settings.require_reason(app, "restore",
                                                                                                   req.get("reason"))))
                return
            if len(parts) == 4 and _num(parts[2]) is not None and parts[3] == "switch":  # {on: true|false, reason}
                if get(app, _num(parts[2])) is None:
                    send_json(h, 404, {"error": "no such calc"})
                    return
                if not isinstance(req.get("on"), bool):
                    send_json(h, 400, {"error": 'send {"on": true} or {"on": false}, and a reason'})
                    return
                send_json(h, 200, switch(app, _num(parts[2]), req["on"], who,
                                         site_settings.require_reason(app, "switch", req.get("reason"))))
                return
            if len(parts) == 4 and parts[3] == "check" and _num(parts[2]) is not None:  # check reach: one target in full
                from baler.single.calc_engine import check_target

                if get(app, _num(parts[2])) is None:
                    send_json(h, 404, {"error": "no such calc"})
                    return
                send_json(h, 200, check_target(app, _num(parts[2]), text_field(req, "target") or None))
                return
            if len(parts) == 6 and _num(parts[2]) is not None and parts[3] == "versions" and _num(parts[4]) is not None \
                    and parts[5] in ("accept", "reject", "rollback"):
                from baler.single import calc_versions

                cid, v = _num(parts[2]), _num(parts[4])
                got = get(app, cid)
                if got is None:
                    send_json(h, 404, {"error": "no such calc"})
                    return
                if v not in {x["version"] for x in got["versions"]}:
                    send_json(h, 404, {"error": f"calc {cid} has no version {v}"})
                    return
                why = site_settings.require_reason(app, parts[5], req.get("reason"))
                if parts[5] == "accept":  # a version with steps not judged: only with override and a reason
                    send_json(h, 200, calc_versions.accept(app, cid, v, who, override=flag(req, "override"),
                                                           reason=why))
                    return
                if parts[5] == "rollback":  # recomputed as a new pending version: the same rule as a save
                    send_json(h, 200, calc_versions.rollback(app, cid, v, who, reason=why, replace=flag(req, "replace")))
                    return
                send_json(h, 200, calc_versions.reject(app, cid, v, who, reason=why))
                return
            if len(parts) == 4 and _num(parts[2]) is not None and parts[3] == "judge-again":
                # {span: id} or nothing (every span not judged): judged again on the next pass
                from baler.single.calc_engine import judge_again

                cid, span = _num(parts[2]), req.get("span")
                if get(app, cid) is None:
                    send_json(h, 404, {"error": "no such calc"})
                    return
                if span is not None and (not _int(span) or not 0 <= span <= MAX_NUMBER):
                    send_json(h, 400, {"error": "span is a span's id from the calc's health (or leave it out)"})
                    return
                if span is not None:
                    with app.pool.connection() as conn:
                        if not conn.execute("SELECT 1 FROM calc_failed WHERE id = ? AND calc_id = ?", (span, cid)).fetchone():
                            send_json(h, 404, {"error": f"calc {cid} has no span {span} not judged"})
                            return
                got = judge_again(app, cid, f"asked by {who}", span)
                audit_calc_now(app, cid, "judge-again", who, {"span": span, **got})
                send_json(h, 200, got)
                return
            if len(parts) == 4 and _num(parts[2]) is not None and parts[3] == "params":
                # {param, scope, ref, value, reason} sets an override; with "clear": true, clears it
                from baler.single import calc_params

                cid = _num(parts[2])
                if get(app, cid) is None:
                    send_json(h, 404, {"error": "no such calc"})
                    return
                args = (app, cid, req.get("param"), req.get("scope"), req.get("ref"))
                req["reason"] = site_settings.require_reason(app, "override", req.get("reason"))
                clear = req.get("clear")
                if not (clear is None or clear is False or clear is True):  # QA B7: "yes" cleared; only true does
                    send_json(h, 400, {"error": "clear is true (to clear the override), or leave it out"})
                elif clear is True and "value" in req:  # QA B7: the value was quietly ignored
                    send_json(h, 400, {"error": "clear: true clears the override: send no value with it"})
                elif clear is True:
                    send_json(h, 200, calc_params.clear_override(*args, who, req.get("reason")))
                elif "value" not in req:
                    send_json(h, 400, {"error": "send {param, scope, ref, value, reason}, or clear: true"})
                else:
                    try:
                        send_json(h, 200, calc_params.set_override(*args, req["value"], who, req.get("reason")))
                    except calc_params.OverrideConflict as exc:
                        send_json(h, 409, {"error": str(exc)})
                return
            if path.rstrip("/") != "/calcs":
                send_json(h, 404, {"error": "no such route"})
                return
            send_json(h, 200, save(app, req, who))
        except PendingConflict as exc:
            send_json(h, 409, {"error": str(exc), "pending": exc.pending})
        except NotFound as exc:
            send_json(h, 404, {"error": str(exc)})
        except SampleFailed as exc:
            send_json(h, 400, {"error": str(exc), "tried": exc.tried})
        except (CalcError, site_settings.SettingError) as exc:
            send_json(h, 400, {"error": str(exc)})
        except Exception as exc:
            from baler.single.calc_versions import VersionError

            if not isinstance(exc, VersionError):
                raise
            send_json(h, 409, {"error": str(exc)})

    @app.route("POST", "/calcs/", "/calcs/mixed/acknowledge")
    def post_mixed_acknowledge(h, app, path, query, body):
        """{point, reason}: an admin has looked at a mixed point (acknowledge_mixed). It stays in no total and keeps
        its mark; it is no longer listed as needing attention."""
        claims = require(h, app, "admin")
        if not claims:
            return
        req = json_body(h)
        if not isinstance(req, dict) or not isinstance(req.get("point"), str):
            send_json(h, 400, {"error": "send {point, reason}"})
            return
        from baler import haystack_api as ha
        from baler.single.edit import _who as who_is  # a key by its name, never its id

        try:
            send_json(h, 200, acknowledge_mixed(app, ha.ref_to_uri(req["point"].strip().lstrip("@")),
                                                who_is(app, claims) or claims["sub"], req.get("reason")))
        except NotFound as exc:
            send_json(h, 404, {"error": str(exc)})
        except CalcError as exc:
            send_json(h, 400, {"error": str(exc)})

    @app.route("POST", "/calcs/", "/calcs/mixed/decide")
    def post_mixed_decide(h, app, path, query, body):
        """{point, series: "one"|"two", reason}: an admin's word on a script's point written under two names
        (decide): one series (a rename) clears the caution; two notes it mixed, with what was computed from it."""
        claims = require(h, app, "admin")
        if not claims:
            return
        req = json_body(h)
        if not isinstance(req, dict) or not isinstance(req.get("point"), str) or not isinstance(req.get("series"), str):
            send_json(h, 400, {"error": "send {point, series: one or two, reason}"})
            return
        from baler import haystack_api as ha
        from baler.single.edit import _who as who_is  # a key by its name, never its id

        try:
            send_json(h, 200, decide(app, ha.ref_to_uri(req["point"].strip().lstrip("@")),
                                     who_is(app, claims) or claims["sub"], req["series"], req.get("reason")))
        except NotFound as exc:
            send_json(h, 404, {"error": str(exc)})
        except CalcError as exc:
            send_json(h, 400, {"error": str(exc)})

    @app.route("DELETE", "/calcs/", "/calcs/{n}")
    def del_calc(h, app, path, query, body):
        claims = require(h, app, "admin")
        if not claims:
            return
        cid = _num(path.rstrip("/").split("/")[2])  # the router let only /calcs/<n> through
        force = (query.get("force") or [""])[0].lower()
        if force not in ("", "0", "1", "true", "false", "yes", "no"):  # "maybe" was quietly no
            send_json(h, 400, {"error": "force is true or false"})
            return
        force = force in ("1", "true", "yes")
        from baler.single.edit import _who as who_is  # a key by its name, never its id
        who = who_is(app, claims) or claims["sub"]
        extra = sorted(set(query) - {"reason", "force"})
        if extra:  # e.g. ?id=55 beside /calcs/54: which one was meant is not guessed (QA4)
            send_json(h, 400, {"error": f"DELETE /calcs/<id> takes reason and force, not {', '.join(extra)}"})
            return
        req = json_body(h)
        try:
            why = site_settings.require_reason(app, "delete", (query.get("reason") or [None])[0] or req.get("reason"))
        except site_settings.SettingError as exc:
            send_json(h, 400, {"error": str(exc)})
            return
        try:
            ok = delete(app, cid, who, force, why)
        except CalcError as exc:
            send_json(h, 409, {"error": str(exc), "dependents": dependents(app, cid)})
            return
        send_json(h, 200 if ok else 404, {"ok": True, "restorable_until": time.time() + KEEP_DELETED_S}
                  if ok else {"error": "no such calc"})
