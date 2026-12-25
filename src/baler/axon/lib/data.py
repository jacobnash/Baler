"""Records and history: read, readAll, readById, toRec(s), and
the history functions hisRead, hisRollup, hisFindAll and hisClip.

Filters and the record functions are a port of Haxall 4.0.6 (Academic Free
License 3.0; Copyright (c) SkyFoundry LLC): haystack Filter.fan (matching, paths through
Refs), axon parser/ExprToFilter.fan (an Axon expression read as a filter),
hxm HxFuncs.fan (read/readAll/readById), haystack Etc.fan (toRec/toRecs).

toPoints is not a port: it is inferred from documentation only (its doc
comment in hx PointFuncs.fan and the toRecList doc in HxFuncs.fan, both AFL
3.0), not compared with Haxall; its docstring lists the cases it refuses.

The history functions are SkySpark functions with no open-source
implementation; what they do here is inferred only from the Project Haystack
`hisRead` operation (open documentation: a grid with `ts` and `val` columns
and `id`/`hisStart`/`hisEnd` grid meta, a range of [start, end)), Haxall's
own sources that call them (`read(temp).hisRead(today)`, AxonFuncs.fan;
`hisRead(range).hisClip.hisRollup(sum, 1day)`, hxEnergystar), the
argument shapes open Axon libraries pass them, and Baler's console API (baler.single.runner: his_read, rollup).  Never from
SkySpark's code or documentation.  Each function's docstring says what is
inferred and what is refused.

Data comes from a DataSource set with `use(source)`; MemoryData holds
records and histories in memory (tests and the measurement harness).
"""

from __future__ import annotations

import contextlib
import contextvars
import datetime as dt
import math

from baler.axon import rt
from baler.axon.lib import FUNCS, LAZY, axfn
from baler.axon.lib.core import FOLD_START, Fold, _foldfn, need, to_int
from baler.axon.rt import (
    EMPTY,
    NA,
    CastErr,
    CoerceErr,
    DateTime,
    Dict,
    EvalErr,
    Fn,
    Grid,
    Number,
    Ref,
    Span,
    UnknownRecErr,
    Unsupported,
    type_name,
)

# --- data sources ------------------------------------------------------------------------


class DataSource:
    """What the runtime needs from a database."""

    def records(self):
        """Every record, as rt.Dict (each with an `id` Ref)."""
        raise NotImplementedError

    def his(self, rec: Dict, span: Span) -> list:
        """The point's history in [span.start, span.end): [(DateTime, value)]
        sorted by time, timestamps in the point's `tz`."""
        raise NotImplementedError


class MemoryData(DataSource):
    def __init__(self, recs=(), his=None):
        self.recs = [r if isinstance(r, Dict) else Dict(r) for r in recs]
        self.by_id = {r._m["id"].id: r for r in self.recs if isinstance(r._m.get("id"), Ref)}
        self.items = his or {}  # id str -> [(DateTime, value)]

    def records(self):
        return list(self.recs)

    def his(self, rec, span):
        items = self.items.get(rec.get("id").id, [])
        return sorted(((t, v) for t, v in items if span.contains(t)), key=lambda x: x[0].utc())


_SOURCE: contextvars.ContextVar = contextvars.ContextVar("baler_axon_data", default=None)


@contextlib.contextmanager
def use(source: DataSource):
    tok = _SOURCE.set(source)
    try:
        yield source
    finally:
        _SOURCE.reset(tok)


def source() -> DataSource:
    s = _SOURCE.get()
    if s is None:
        raise Unsupported("no database: this code reads records (set one with baler.axon.lib.data.use)")
    return s


def read_by_id(ref: Ref, checked: bool = True):
    for r in source().records():
        rid = r._m.get("id")
        if isinstance(rid, rt.Refused):
            raise Unsupported("a record whose id is not known")
        if isinstance(rid, Ref) and rid.id == ref.id:
            return r
    if checked:
        raise UnknownRecErr(f"@{ref.id}")
    return None


# --- filters (haystack Filter) -------------------------------------------------------------


class Filter:
    def matches(self, rec: Dict) -> bool:
        raise NotImplementedError


class _Simple(Filter):
    def __init__(self, path: list[str]):
        self.path = path

    def matches(self, rec):
        return self._at(rec.get(self.path[0]), 0)

    def _at(self, val, level):
        if isinstance(val, list):
            for x in val:
                if isinstance(x, Ref) and self._at(x, level):
                    return True
        if level + 1 < len(self.path):
            if isinstance(val, Ref):
                val = read_by_id(val, False)
            if isinstance(val, Dict):
                return self._at(val.get(self.path[level + 1]), level + 1)
            if isinstance(val, DateTime):
                nxt = self.path[level + 1]
                if nxt == "date":
                    return self._at(val.date(), level + 1)
                if nxt == "time":
                    return self._at(val.time(), level + 1)
                if nxt == "tz":
                    return self._at(val.tz, level + 1)
            if isinstance(val, list):
                return False
            val = None
        return self.val_ok(val)


class Has(_Simple):
    def val_ok(self, v):
        return v is not None


class Missing(_Simple):
    def val_ok(self, v):
        return v is None


class Eq(_Simple):
    def __init__(self, path, val):
        super().__init__(path)
        self.val = val

    def val_ok(self, v):
        return rt.equals(v, self.val)  # Fantom ==: Numbers by value and unit


class Ne(Eq):
    def val_ok(self, v):
        return v is not None and not rt.equals(v, self.val)


class Cmp(Eq):
    def __init__(self, path, val, op):
        super().__init__(path, val)
        self.op = op

    def val_ok(self, v):
        if v is None or rt.type_name(v) != rt.type_name(self.val) or isinstance(v, bool) != isinstance(self.val, bool):
            return False
        if isinstance(v, Number):
            if v.unit != self.val.unit:
                return False
            c = rt.fcmp(v.val, self.val.val)
        else:
            c = rt.compare(v, self.val)
        return {"<": c < 0, "<=": c <= 0, ">": c > 0, ">=": c >= 0}[self.op]


class And(Filter):
    def __init__(self, a, b):
        self.a, self.b = a, b

    def matches(self, rec):
        return self.a.matches(rec) and self.b.matches(rec)


class Or(And):
    def matches(self, rec):
        return self.a.matches(rec) or self.b.matches(rec)


# Filter.toStr (haystack Filter.fan): the message of read's UnknownRecErr (hxFolio: the filter's
# toStr).  Reproduced for has, missing, and, or; an and/or is normalized as Filter.logic does
# (parts of a deep and/or gathered and sorted by Filter.compare: type, then argA, then argB; a
# FilterPath compares by its toStr).  None for a filter whose toStr is not reproduced.

_FTYPE = {"has": 0, "missing": 1, "and": 8, "or": 9}


def _ftype(f):
    return "or" if isinstance(f, Or) else "and" if isinstance(f, And) else \
        "has" if type(f) is Has else "missing" if type(f) is Missing else None


def _fnorm(f):
    """(type, argA, argB, toStr) of the normalized filter, or None."""
    t = _ftype(f)
    if t in ("has", "missing"):
        p = "->".join(f.path)
        return (t, p, None, p if t == "has" else "not " + p)
    if t is None:
        return None
    parts = []

    def find(x):
        if _ftype(x) == t:
            find(x.a)
            find(x.b)
        else:
            parts.append(_fnorm(x))
    find(f)
    if None in parts:
        return None
    import functools
    parts.sort(key=functools.cmp_to_key(_fcmp))
    q = parts[0]
    for b in parts[1:]:
        q = (t, q, b, _wrap(q, t) + " " + t + " " + _wrap(b, t))
    return q


def _wrap(x, op):
    return "(" + x[3] + ")" if x[0] in ("and", "or") and x[0] != op else x[3]


def _fcmp(x, y):
    def c(a, b):
        if a is None or b is None:
            return 0 if a is b else (-1 if a is None else 1)
        if isinstance(a, tuple):
            return _fcmp(a, b)
        return (a > b) - (a < b)
    return (_FTYPE[x[0]] > _FTYPE[y[0]]) - (_FTYPE[x[0]] < _FTYPE[y[0]]) or c(x[1], y[1]) or c(x[2], y[2])


def filter_str(f) -> str | None:
    n = _fnorm(f)
    return None if n is None else n[3]


class NotFilter:
    """An expression Haxall cannot read as a filter: an error when used."""

    def __init__(self, msg):
        self.msg = msg


def f_val(v):
    """ExprToFilter.toVal: a scalar Haystack value."""
    k = rt.kind(v)
    if k is None:
        return NotFilter(f"Cannot use value type '{type_name(v)}' in filter")
    if k == "Dict":
        return NotFilter("Cannot use Dict in filter (try using '->' operator)")
    if k in ("List", "Grid"):
        return NotFilter(f"Cannot use {k} in filter")
    return v


class _Builders:
    """What generated code calls as `F.<name>` to build a filter."""


def f_has(path):
    return Has(path)


def f_missing(path):
    return Missing(path)


def f_cmp(op, path, val):
    if isinstance(val, NotFilter):
        return val
    if op == "==":
        return Eq(path, val)
    if op == "!=":
        return Ne(path, val)
    return Cmp(path, val, op)


def f_and(a, b):
    return a if isinstance(a, NotFilter) else b if isinstance(b, NotFilter) else And(a, b)


def f_or(a, b):
    return a if isinstance(a, NotFilter) else b if isinstance(b, NotFilter) else Or(a, b)


def f_not(msg):
    return NotFilter(msg)


def to_filter(f):
    if isinstance(f, NotFilter):
        raise EvalErr(f"Expr is not a filter; {f.msg}")
    if not isinstance(f, Filter):
        raise EvalErr(f"Expr is not a filter; {type_name(f)}")
    return f


# --- compile-time: an Axon expression as a filter (ExprToFilter) -------------------------------

_KEYWORDS = {"and", "or", "not", "if", "else", "do", "end", "try", "catch", "throw", "return", "true", "false",
             "null", "defcomp"}
_CMP = {"eq": "==", "ne": "!=", "lt": "<", "le": "<=", "gt": ">", "ge": ">="}


def compile_filter(c, e) -> str:
    """Python building the Filter for expression `e` (Compiler c)."""
    if e.type == "literal" and isinstance(e.val, str) and e.val not in _KEYWORDS:
        return "F.not_('String literal')"
    return _filter(c, e)


def _filter(c, e) -> str:
    t = e.type
    if t == "var" and c.scope.owner(e.name) is not None:
        c.fail(f"variable '{e.name}' used as a filter (Haxall uses its value if it is a Filter; not "
               f"reproduced)", e)
    if t == "call" and e.func.type == "var" and e.func.name in ("parseFilter", "parseSearch"):
        c.fail(f"{e.func.name} in a filter is not supported", e)
    if t == "literal" and isinstance(e.val, rt.Symbol):
        c.fail("a symbol filter (^tag) is not supported", e)
    if t in ("var", "literal", "trapCall"):
        return f"F.has({_path(c, e)})"
    if t in _CMP:
        path = _path(c, e.lhs)
        (v,) = c.exprs([e.rhs])
        return f"F.cmp({_CMP[t]!r}, {path}, F.val({v}))"
    if t in ("and", "or"):
        return f"F.{t}_({_filter(c, e.lhs)}, {_filter(c, e.rhs)})"
    if t == "not":
        return f"F.missing({_path(c, e.operand)})"
    if t == "topName":
        c.fail("a spec filter is not supported", e)
    return f"F.not_({('Not a filter expr: [' + t + ']')!r})"


def _path(c, e) -> str:
    if e.type == "var":
        return repr([e.name])
    if e.type == "trapCall":
        names = []
        while True:
            target, name = e.args
            names.insert(0, name.val)
            if target.type == "var":
                names.insert(0, target.name)
                return repr(names)
            if target.type != "trapCall":
                break
            e = target
    elif e.type == "literal" and isinstance(e.val, str):
        return repr([e.val])
    c.fail("not a tag path in a filter (Haxall raises an error here; not reproduced)", e)


def _lazy(name, nfilter_args=1):
    def tr(c, args, e):
        args = list(args)
        if not args:
            c.fail(f"{name} needs a filter", e)
        filt = compile_filter(c, args[0])
        rest = c.exprs(args[1:])
        return f"ax.{name}({', '.join([filt] + rest)})"
    LAZY[name] = tr


for _n in ("read", "readAll", "readAllStream"):
    _lazy(_n)


# --- record functions -------------------------------------------------------------------------


def _matching(filt) -> list:
    filt = to_filter(filt)
    return [r for r in source().records() if filt.matches(r)]


@axfn()
def read(filter, checked=True):
    """The first record matching the filter (which one, when several match,
    is the database's order, as in Haxall)."""
    filt = to_filter(filter)
    for r in _matching(filt):
        return r
    if rt.truth(checked):
        msg = filter_str(filt)
        if msg is None:
            raise Unsupported("read with no match: Haxall's UnknownRecErr message (the filter's toStr) is "
                              "reproduced only for has, missing, and, or")
        raise UnknownRecErr(msg)
    return None


@axfn()
def readAll(filter, opts=None):
    """Haxall's readAll: the matching records as a grid (Etc.makeDictsGrid
    column order: id first, mod last).  Row order is the database's (Folio
    does not define one); the options are not supported."""
    if opts is not None and not need(opts, Dict, "Dict").is_empty():
        raise Unsupported("readAll options")
    return dicts_grid(_matching(filter))


@axfn()
def readAllStream(filter):
    from baler.axon.lib.core import Stream
    recs = _matching(filter)
    return Stream(lambda: iter(recs))


@axfn()
def readById(id, checked=True):
    if id is None:
        id = Ref("null")
    return read_by_id(need(id, Ref, "Ref"), rt.truth(checked))


@axfn()
def toRec(val):
    if isinstance(val, Dict):
        return val
    if isinstance(val, Grid):
        if not val.rows:
            raise CoerceErr("Grid is empty")
        return val.rows[0]
    if isinstance(val, list):
        if not val or val[0] is None:
            raise CoerceErr("List is empty")
        return toRec(val[0])
    if isinstance(val, Ref):
        return read_by_id(val)
    raise CoerceErr(f"Cannot coerce toRec: {type_name(val)}")


def to_recs(val) -> list:
    if val is None:
        return []
    if isinstance(val, Dict):
        return [val]
    if isinstance(val, Ref):
        return [read_by_id(val)]
    if isinstance(val, Grid):
        if val.meta.has("navFilter"):
            raise Unsupported("a navFilter grid")
        return list(val.rows)
    if isinstance(val, list):
        if not val:
            return []
        if all(isinstance(x, Dict) for x in val):
            return list(val)
        if all(isinstance(x, Ref) for x in val):
            return [read_by_id(x) for x in val]
        raise CoerceErr(f"Cannot convert toRecs: List of {type_name(val[0])}")
    raise CoerceErr(f"Cannot coerce toRecs: {type_name(val)}")


@axfn()
def toRecList(val):
    return to_recs(val)


@axfn()
def toRecId(val):
    return to_id(val)


def to_id(val) -> Ref:
    if isinstance(val, Ref):
        return val
    if isinstance(val, Dict):
        return val.get("id")
    if isinstance(val, Grid):
        if not val.rows or val.rows[0].get("id") is None:
            raise CoerceErr("Grid is empty")
        return val.rows[0].get("id")
    raise CoerceErr(f"Cannot coerce to id: {type_name(val)}")


def dicts_grid(rows: list) -> Grid:
    """Etc.makeDictsGrid(null, rows)."""
    from baler.axon.lib.core import _dicts_grid
    return _dicts_grid(EMPTY, rows)


# toPoints: inferred from documentation only (the toPoints doc comment, hx
# PointFuncs.fan, AFL 3.0; the toRecList doc, HxFuncs.fan, AFL 3.0), never
# from an implementation and not compared with Haxall.
_TO_POINTS_TAGS = ("point", "site", "space", "equip", "device")


def _to_points_children(rec: Dict, kind: str, index: dict) -> list:
    """The points whose `<kind>Ref` is rec (doc: "recs with `equip` are mapped
    to points with parent `equipRef`", likewise site, space, device).  `index`
    caches, per call, {kind: {parent id: [points in database order]}} so many
    recs cost one pass over the database per kind."""
    rid = rec._m.get("id")
    if not isinstance(rid, Ref):
        raise Unsupported(f"toPoints of a {kind} rec without an id Ref (its points cannot be found)")
    if kind not in index:
        tag, by = kind + "Ref", {}
        for p in source().records():
            if not p.has("point"):
                continue
            v = p._m.get(tag)
            if v is None:
                continue
            if not isinstance(v, Ref):  # also rt.Refused
                raise Unsupported(f"toPoints: a point whose {tag} is not a Ref")
            by.setdefault(v.id, []).append(p)
        index[kind] = by
    # Inference: one rec's points come in database order, as readAll's rows
    # do here; the doc names no order.
    return list(index[kind].get(rid.id, ()))


@axfn()
def toPoints(recs):
    """Map recs to a grid of points: inferred from documentation, not compared
    with Haxall.  Sources: the toPoints doc comment (Haxall hx PointFuncs.fan,
    AFL 3.0) and the toRecList doc (HxFuncs.fan, AFL 3.0); nothing else.

    `recs` is anything toRecList accepts (null, Ref, Ref list, Dict, Dict
    list, Grid).  A rec with `point` maps to itself; a rec with `site`,
    `space`, `equip` or `device` maps to the points whose `siteRef`,
    `spaceRef`, `equipRef` or `deviceRef` is that rec.  With no mapping found
    (no recs, or no rec carrying any of those tags, or recs whose points are
    none) the result is an empty grid.

    Inferred, not documented: the grid is built as readAll's is
    (Etc.makeDictsGrid: id first, the other columns sorted, no grid meta, the
    no-column empty grid when there are no rows); one site/space/equip/device
    rec's points come in database order.

    Refused (Unsupported), because the doc does not say:
    - a rec carrying more than one of point/site/space/equip/device (which
      mapping applies, or whether both do);
    - a rec carrying none of them alongside recs that do map (skipped or an
      error);
    - the same point reached more than once (repeated or deduplicated);
    - more than one rec contributing points, unless their points in input
      order are also in database order (the doc names no row order);
    - several points where one has no id Ref (duplicates and order cannot be
      checked);
    - a site/space/equip/device rec without an id Ref, and a point whose
      siteRef/spaceRef/equipRef/deviceRef is not a Ref;
    - a navFilter grid (as toRecList here).
    """
    groups = []  # per rec: its points, or None for a rec carrying none of the tags
    index: dict = {}
    for r in to_recs(recs):
        kinds = [t for t in _TO_POINTS_TAGS if r.has(t)]
        if len(kinds) > 1:
            raise Unsupported(f"toPoints of a rec with more than one of point/site/space/equip/device "
                              f"({', '.join(kinds)})")
        if not kinds:
            groups.append(None)
        elif kinds[0] == "point":
            groups.append([r])  # doc: "mapped as themselves"
        else:
            groups.append(_to_points_children(r, kinds[0], index))
    mapped = [g for g in groups if g is not None]
    if not mapped:
        return dicts_grid([])  # doc: "Return empty grid if no mapping is found"
    if len(mapped) < len(groups):
        raise Unsupported("toPoints of a rec with none of point/site/space/equip/device alongside recs that map")
    rows = [p for g in mapped for p in g]
    if len(rows) > 1:
        ids = [p._m.get("id") for p in rows]
        if not all(isinstance(i, Ref) for i in ids):
            raise Unsupported("toPoints with several points, one without an id Ref")
        if len({i.id for i in ids}) < len(ids):
            raise Unsupported("toPoints reaching the same point more than once (repeat or dedupe: the doc does "
                              "not say)")
        if sum(1 for g in mapped if g) > 1:
            pos = {}
            for k, r in enumerate(source().records()):
                rid = r._m.get("id")
                if isinstance(rid, Ref):
                    pos.setdefault(rid.id, k)
            at = [pos.get(i.id) for i in ids]
            if None in at or at != sorted(at):
                raise Unsupported("toPoints row order across several recs (input order and database order "
                                  "differ; the doc names no order)")
    return dicts_grid(rows)


def deref(ref: Ref) -> Dict:
    return read_by_id(ref)


# --- spans ----------------------------------------------------------------------------------


def to_span(x, tz: str | None = None) -> Span:
    """haystack Etc.toSpan, for the values that do not read the clock."""
    if isinstance(x, Span):
        if tz is not None and x.aligns_to_dates():
            return Span.of_dates(x.start.date(), x.end.date(), tz)
        return x
    if isinstance(x, rt.Range):
        s, e = x.start, x.end
        if isinstance(s, DateTime) or isinstance(e, DateTime):
            if s is not None and not isinstance(s, DateTime) and type(s) is dt.date and isinstance(e, DateTime):
                s = rt.midnight(s, e.tz)
            if e is not None and not isinstance(e, DateTime) and type(e) is dt.date and isinstance(s, DateTime):
                e = rt.midnight(e + dt.timedelta(days=1), s.tz)
            if isinstance(s, DateTime) and isinstance(e, DateTime):
                return to_span(Span(s, e), tz)
    if isinstance(x, DateTime):
        return Span(x, x)
    if isinstance(x, str):
        raise Unsupported("a span from a string")
    ds = to_date_span(x)
    zone = tz if tz is not None else rt.DEFAULT_TZ
    return Span.of_dates(ds.start, ds.end + dt.timedelta(days=1), zone)


def to_date_span(x) -> rt.DateSpan:
    """haystack Etc.toDateSpan (not the clock-reading cases)."""
    if isinstance(x, Fn):
        raise Unsupported("a span function (reads the clock)")
    if isinstance(x, rt.DateSpan):
        return x
    if type(x) is dt.date:
        return rt.DateSpan(x, x, "day")
    if isinstance(x, Span):
        if not x.aligns_to_dates():
            return rt.DateSpan(x.start.date(), x.end.date())
        raise Unsupported("DateSpan of a date-aligned Span (period detection)")
    if isinstance(x, rt.Range):
        s, e = x.start, x.end
        if type(s) is dt.date:
            if type(e) is not dt.date:
                raise CastErr(f"{type_name(e)} cannot be cast to Date")
            return rt.DateSpan(s, e)
        if isinstance(s, DateTime) and isinstance(e, DateTime):
            ed = e.date()
            if e.time() == rt.Time(0, 0):
                ed -= dt.timedelta(days=1)
            return rt.DateSpan(s.date(), ed)
    if isinstance(x, Number):
        y = to_int(x)
        if 1900 < y < 2100:
            return rt.DateSpan(dt.date(y, 1, 1), dt.date(y, 12, 31), "year")
    if isinstance(x, str):
        raise Unsupported("DateSpan.fromStr")
    raise CoerceErr(f"Cannot coerce toDateSpan: {rt.to_str(x) if x is not None else 'null'}")


@axfn()
def toSpan(x, tz=None):
    if x is None:
        raise Unsupported("toSpan(null) (the context's default span reads the clock)")
    return to_span(x, None if tz is None else rt.tz_name(need(tz, str, "Str")))


@axfn()
def toDateSpan(x):
    if x is None:
        raise Unsupported("toDateSpan(null) (the context's default span reads the clock)")
    return to_date_span(x)


# --- history ---------------------------------------------------------------------------------


@axfn()
def hisRead(points, span, opts=None):
    """Read history.  Inferred (see the module docstring), not ported:
      - `span` is anything toSpan takes; a point's items are those with
        span.start <= ts < span.end (the Haystack hisRead range rule);
      - one point: a grid with columns `ts` and `val`, grid meta `id`
        (the point's id), `hisStart`, `hisEnd` (the span's bounds);
      - several points: a `ts` column and one column per point, `v0`,
        `v1`, ... in the order given, each column's meta the point's `id`;
        a row per distinct timestamp, missing values null.
    Timestamps are in the point's `tz` (the first point's, for several).
    Refused: options, a point without `his`, points in different time zones,
    and anything that is not a point record (a bare Ref is read first)."""
    if opts is not None and not need(opts, Dict, "Dict").is_empty():
        raise Unsupported("hisRead options")
    recs = to_recs(points)
    if not recs:
        raise Unsupported("hisRead of no points")
    for r in recs:
        if not r.has("point") or not r.has("his"):
            raise Unsupported("hisRead of a record that is not a his point")
    tzs = {r.get("tz") for r in recs}
    if len(tzs) != 1 or not isinstance(next(iter(tzs)), str):
        raise Unsupported("hisRead of points without one shared tz")
    tz = rt.tz_name(next(iter(tzs)))
    sp = to_span(span, tz)
    if sp.tz != tz:
        sp = Span(DateTime(sp.start.utc(), tz), DateTime(sp.end.utc(), tz))
    series = [[(DateTime(t.utc(), tz), v) for t, v in source().his(r, sp)] for r in recs]
    if len(recs) == 1:
        meta = Dict({"id": recs[0].get("id"), "hisStart": sp.start, "hisEnd": sp.end})
        return Grid([rt.Col("ts"), rt.Col("val")], [Dict({"ts": t, "val": v}) for t, v in series[0]], meta)
    rows: dict = {}
    for i, s in enumerate(series):
        for t, v in s:
            rows.setdefault(t.utc(), {"ts": t})[f"v{i}"] = v
    cols = [rt.Col("ts")] + [rt.Col(f"v{i}", Dict({"id": r.get("id")})) for i, r in enumerate(recs)]
    meta = Dict({"hisStart": sp.start, "hisEnd": sp.end})
    return Grid(cols, [Dict(rows[k]) for k in sorted(rows)], meta)


_ROLLUP_FOLDS = ("sum", "avg", "min", "max", "count")


@axfn()
def hisRollup(his, fold, interval):
    """Roll a history grid up into time buckets.  Inferred (see the module
    docstring), not ported:
      - buckets are `interval` long, aligned to midnight in the grid's time
        zone (so the interval must divide a day: 1min ... 1day);
      - each bucket's row has the bucket's start as `ts`, and each value
        column folded over the bucket's non-null values with `fold`;
      - buckets with no timestamps are left out;
      - grid meta and column meta are kept.
    Refused: a fold other than sum/avg/min/max/count, an interval that does
    not divide a day, timestamps in a DST transition day (bucket alignment
    across a 23 or 25 hour day is not known)."""
    g = need(his, Grid, "Grid")
    # the core fold itself, not a user function that happens to be named like it
    if not isinstance(fold, Fn) or fold.name not in _ROLLUP_FOLDS or FUNCS.get(fold.name) is not fold:
        raise Unsupported("hisRollup with a fold other than sum/avg/min/max/count")
    iv = need(interval, Number, "Number")
    secs = rt.duration_secs(iv)
    if secs is None or secs <= 0 or 86400 % secs:
        raise Unsupported("hisRollup with an interval that does not divide a day")
    if g.col("ts") is None:
        raise Unsupported("hisRollup of a grid without ts")
    names = [c.name for c in g.cols if c.name != "ts"]
    buckets: dict = {}
    for r in g.rows:
        t = r.get("ts")
        if not isinstance(t, DateTime):
            raise Unsupported("hisRollup of a row without a DateTime ts")
        day = t.date()
        start = rt.midnight(day, t.tz)
        nxt = rt.midnight(day + dt.timedelta(days=1), t.tz)
        if (nxt.utc() - start.utc()).total_seconds() != 86400:
            raise Unsupported("hisRollup across a DST transition day")
        off = (t.utc() - start.utc()).total_seconds()
        b = start.utc() + dt.timedelta(seconds=off - off % secs)
        buckets.setdefault(b, (DateTime(b, t.tz), []))[1].append(r)
    out = []
    for b in sorted(buckets):
        ts, rs = buckets[b]
        row = {"ts": ts}
        for n in names:
            acc = _foldfn(fold.name)(FOLD_START, None)
            for r in rs:
                v = r.get(n)
                if v is not None:
                    acc.add(v)
            row[n] = acc.finish()
        out.append(Dict(row))
    return Grid(g.cols, out, g.meta)


# --- functions as values --------------------------------------------------------------------


@axfn()
def evalToFunc(expr):
    """Haxall evalToFunc: evaluate the expression; it must give a function."""
    from baler.axon.compiler import ConversionError, compile_expr
    src = need(expr, str, "Str")
    try:
        code = compile_expr(src, "axon_expr")
    except ConversionError as e:
        raise Unsupported(f"evalToFunc: {e}") from e
    ns: dict = {}
    exec(compile(code, "<evalToFunc>", "exec"), ns)  # noqa: S102 - code the Axon compiler generated, not raw Python
    f = ns["axon_expr"]()
    if not isinstance(f, Fn):
        raise CastErr(f"{type_name(f)} cannot be cast to Fn")
    return f


class _FuncMeta(Dict):
    """A function's meta (Haxall TopFn.meta): only `name` is reproduced;
    reading anything else raises Unsupported."""

    __slots__ = ()

    def get(self, name, default=None):
        if name == "name":
            return Dict.get(self, name, default)
        raise Unsupported(f"func(...)->{name} (function meta other than name)")

    def has(self, name):
        if name == "name":
            return True
        raise Unsupported(f"func(...) has {name}")

    def keys(self):
        raise Unsupported("the tags of a function's meta")

    items = keys


@axfn()
def func(name, checked=True):
    from baler.axon.lib import FUNCS
    if isinstance(name, Fn):
        if not name.native:
            raise Unsupported("func() of a lambda")
        name = name.name
    if not isinstance(name, str):
        raise Unsupported(f"func() of a {type_name(name)}")
    f = FUNCS.get(name)
    if f is None:
        if rt.truth(checked):
            raise EvalErr(f"Unknown symbol '{name}'")  # Haxall 4.0.6: an EvalErr with no cause (HxCoreLibTest)
        return None
    return _FuncMeta({"name": name})


_ = (Fold, NA, math)  # imported for the folds' protocol


F = _Builders()
F.has, F.missing, F.cmp, F.and_, F.or_, F.not_, F.val = f_has, f_missing, f_cmp, f_and, f_or, f_not, f_val


# --- iterating dates (AxonFuncs.eachDay/eachMonth, haystack DateSpan.eachDay/eachMonth) ----------------


@axfn()
def eachDay(dates, fn):
    span = to_date_span(dates)
    d = span.start
    while d <= span.end:
        rt.call(fn, d)
        d += dt.timedelta(days=1)


@axfn()
def eachMonth(dates, fn):
    span = to_date_span(dates)
    d, cur = span.start, None
    while d <= span.end:
        if (d.year, d.month) != cur:
            cur = (d.year, d.month)
            rt.call(fn, rt.DateSpan.month(d.year, d.month))
        d += dt.timedelta(days=1)


# --- history grids: hisFindAll, hisClip --------------------------------------------------------
#
# Neither has an open-source implementation, and no open source settles what
# they do; what is here is inferred (and every test of it is hand-worked).
# Haxall 4.0.6 only calls hisClip (in hxEnergystar EnergyStarFuncs:
# `hisRead(range).hisClip.hisRollup(sum, 1day)`); open Axon libraries pass
# hisFindAll a predicate.  Whatever that does not settle is refused: a row
# exactly at hisStart or hisEnd for hisClip, a predicate of more than one
# parameter for hisFindAll.  hisJoin is refused by name (lib.REFUSED).


def _his_cols(g: Grid, what: str):
    """The grid's single value column (refusing any other shape)."""
    if g.col("ts") is None:
        raise Unsupported(f"{what} of a grid without a ts column")
    vals = [c for c in g.cols if c.name != "ts"]
    if len(vals) != 1:
        raise Unsupported(f"{what} of a grid with {len(vals)} value columns (only one is inferred)")
    for r in g.rows:
        if not isinstance(r.get("ts"), DateTime):
            raise Unsupported(f"{what} of a row without a DateTime ts")
    return vals[0]


@axfn()
def hisFindAll(his, fn):
    """Inferred: keep the rows of a one-column history grid for which
    `fn(val)` gives true; the grid's columns and meta are kept.  Refused: a
    function of more than one parameter (what else it would be passed is not
    known), a grid with more than one value column, a null value (whether it
    is skipped or passed is not known), and a result that is not a Bool."""
    g = need(his, Grid, "Grid")
    col = _his_cols(g, "hisFindAll")
    if not isinstance(fn, Fn) or fn.arity != 1:
        raise Unsupported("hisFindAll with a function that is not of one parameter (only fn(val) is inferred)")
    out = []
    for r in g.rows:
        v = r.get(col.name)
        if v is None:
            raise Unsupported("hisFindAll over a null value")
        keep = rt.call(fn, v)
        if keep is not True and keep is not False:
            raise Unsupported(f"hisFindAll with a function that gives {type_name(keep)}, not Bool")
        if keep:
            out.append(r)
    return Grid(g.cols, out, g.meta)


@axfn()
def hisClip(his):
    """Inferred: drop the rows outside the grid's `hisStart`/`hisEnd` meta
    (Haxall's `hisRead(range).hisClip`); columns and meta are kept.  Refused:
    a grid without DateTime hisStart and hisEnd, and a row exactly at
    hisStart or hisEnd (whether either end is inclusive is not known)."""
    g = need(his, Grid, "Grid")
    start, end = g.meta.get("hisStart"), g.meta.get("hisEnd")
    if not isinstance(start, DateTime) or not isinstance(end, DateTime):
        raise Unsupported("hisClip of a grid without DateTime hisStart and hisEnd meta")
    if g.col("ts") is None:
        raise Unsupported("hisClip of a grid without a ts column")
    out = []
    for r in g.rows:
        t = r.get("ts")
        if not isinstance(t, DateTime):
            raise Unsupported("hisClip of a row without a DateTime ts")
        if t.utc() in (start.utc(), end.utc()):
            raise Unsupported("hisClip of a row exactly at hisStart or hisEnd")
        if start.utc() < t.utc() < end.utc():
            out.append(r)
    return Grid(g.cols, out, g.meta)


