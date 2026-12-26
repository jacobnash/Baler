"""Axon's core functions: collections, folds, streams, strings, types.

A port of Haxall 4.0.6's src/core/axon/fan/lib/AxonFuncs.fan and the
haystack/Fantom behaviour those functions rely on (haystack Fold.fan,
Etc.fan, axon stream/*.fan; Fantom 1.0.83 sys List/Str/Int).  Copyright (c)
2009-2026, SkyFoundry LLC and Brian Frank and Andy Frank; Academic Free
License 3.0 (see ../HAXALL_LICENSE).  Where the original calls a Fantom
method dynamically on a type this port does not cover, the port raises
rt.Unsupported instead of guessing.
"""

from __future__ import annotations

import datetime as dt
import functools
import math

from baler.axon import rt
from baler.axon.lib import axfn
from baler.axon.rt import (
    EMPTY,
    NA,
    REMOVE,
    ArgErr,
    CastErr,
    Dict,
    Fn,
    Grid,
    IndexErr,
    Number,
    Unsupported,
    check_refused,
    equals,
    type_name,
)
from baler.axon.values import MARKER

# --- helpers -----------------------------------------------------------------------


def arg_err(fn: str, val) -> ArgErr:
    return ArgErr(f"{fn} not supported for type: {type_name(val)}")


def need(v, t, what: str):
    if v is None:
        raise rt.NullErr(f"{what} is null")
    if not isinstance(v, t) or (t is Number and isinstance(v, bool)):
        raise CastErr(f"{type_name(v)} cannot be cast to {what}")
    return v


def typed(v, t, what: str):
    """A parameter Haxall declares with a Fantom type (reached by reflection):
    a value of another type is an ArgErr ("argument type mismatch"); null
    gets through to the body, where using it is a NullErr."""
    if v is None:
        raise rt.NullErr(f"{what} is null")
    if not isinstance(v, t) or (t is Number and isinstance(v, bool)):
        raise ArgErr("java.lang.IllegalArgumentException: argument type mismatch")
    return v


def to_int(n) -> int:
    """Fantom Float.toInt: truncation (NaN -> 0, +-INF -> Int max/min)."""
    f = need(n, Number, "Number").val
    if math.isnan(f):
        return 0
    if math.isinf(f):
        return 2**63 - 1 if f > 0 else -(2**63)
    return int(f)


def num(i) -> Number:
    return Number(float(i))


def bmp(s: str) -> str:
    """Strings indexed by position: Fantom indexes UTF-16 code units; refuse
    the strings where that differs from Python's code points."""
    if any(ord(c) > 0xFFFF for c in s):
        raise Unsupported("string with characters outside the BMP (UTF-16 indexing)")
    return s


def is_list(v) -> bool:
    return isinstance(v, list)


def call(fn, *args):
    if not isinstance(fn, Fn):
        raise CastErr(f"{type_name(fn)} cannot be cast to Fn")
    return fn(*args)


def truth(v) -> bool:
    return rt.truth(v)


def _norm_index(size: int, i: int) -> int:
    j = i + size if i < 0 else i
    if j < 0 or j >= size:
        raise IndexErr(str(i))
    return j


# --- equality, size, get --------------------------------------------------------------


def deep_eq(a, b) -> bool:
    """haystack Etc.eq: lists, dicts and grids by content."""
    if isinstance(a, list) and isinstance(b, list):
        return len(a) == len(b) and all(deep_eq(x, y) for x, y in zip(a, b))
    if isinstance(a, Dict) and isinstance(b, Dict):
        if len(a) != len(b):
            return False
        return all(b.has(k) and deep_eq(b.get(k), v) for k, v in a.items())
    if isinstance(a, Grid) and isinstance(b, Grid):
        if not deep_eq(a.meta, b.meta) or len(a.cols) != len(b.cols) or len(a.rows) != len(b.rows):
            return False
        for x, y in zip(a.cols, b.cols):
            if x.name != y.name or not deep_eq(x.meta, y.meta):
                return False
        return all(deep_eq(a.rows[i].get(c.name), b.rows[i].get(c.name)) for i in range(len(a.rows)) for c in a.cols)
    return equals(a, b)


@axfn("equals")
def equals_(a, b):
    return deep_eq(a, b)


@axfn()
def isEmpty(val):
    if isinstance(val, Dict):
        return val.is_empty()
    if isinstance(val, (str, list)):
        return len(val) == 0
    if isinstance(val, Grid):
        return len(val.rows) == 0
    if val is None:
        raise rt.NullErr("isEmpty on null")
    # `val->isEmpty`: these types have no isEmpty slot (checked in Haxall)
    if isinstance(val, (Number, bool, dt.date, rt.Time, rt.DateTime, rt.Uri, rt.Ref)) or val is MARKER:
        raise rt.UnknownSlotErr(f"{type_name(val)}.isEmpty")
    raise Unsupported(f"isEmpty on {type_name(val)}")


@axfn()
def size(val):
    if isinstance(val, list):
        return num(len(val))
    if isinstance(val, Grid):
        return num(len(val.rows))
    if isinstance(val, Dict):
        raise arg_err("size", val)
    if isinstance(val, str):
        return num(len(bmp(val)))
    if val is None:
        raise rt.NullErr("size on null")
    # `val->size`: these types have no size slot (checked in Haxall)
    if isinstance(val, (Number, bool, dt.date, rt.Time, rt.DateTime, rt.Uri)) or val is MARKER:
        raise rt.UnknownSlotErr(f"{type_name(val)}.size")
    raise Unsupported(f"size on {type_name(val)}")


def _range_of(r: rt.Range, size: int) -> tuple[int, int]:
    """Fantom Range (inclusive) resolved against a size, as List.getRange."""
    s, e = to_int(r.start), to_int(r.end)
    if s < 0:
        s += size
    if e < 0:
        e += size
    if s < 0 or e + 1 < s or e >= size and not (s == size and e + 1 == s):
        raise IndexErr(f"{to_int(r.start)}..{to_int(r.end)}")
    return s, e + 1


@axfn()
def get(val, key):
    check_refused(val)
    if isinstance(val, Dict):
        if not isinstance(key, str):
            raise CastErr(f"{type_name(key)} cannot be cast to Str")
        return check_refused(val.get(key))
    if isinstance(key, rt.Range):
        if isinstance(val, (list, str)):
            seq = bmp(val) if isinstance(val, str) else val
            s, e = _range_of(key, len(seq))
            return seq[s:e]
        if isinstance(val, Grid):
            s, e = _range_of(key, len(val.rows))
            return Grid(val.cols, val.rows[s:e], val.meta)
        raise Unsupported(f"get range on {type_name(val)}")
    if isinstance(val, str):
        s = bmp(val)
        return num(ord(s[_norm_index(len(s), to_int(key))]))
    if isinstance(val, list):
        return val[_norm_index(len(val), to_int(key))]
    if isinstance(val, Grid):
        return val.rows[_norm_index(len(val.rows), to_int(key))]
    raise Unsupported(f"get on {type_name(val)}")


def _safe_range(size: int, r: rt.Range) -> tuple[int, int]:
    s, e = to_int(r.start), to_int(r.end)
    if s < 0:
        s = size + s
    if e < 0:
        e = size + e
    if s >= size or e < 0:
        return 0, 0
    s = max(s, 0)
    e = min(e, size - 1)
    return s, e + 1


@axfn()
def getSafe(val, key):
    rng = None
    index = 0
    if isinstance(key, Number):
        index = to_int(key)
    elif isinstance(key, rt.Range):
        rng = key
    else:
        raise CastErr(f"{type_name(key)} cannot be cast to ObjRange")
    if isinstance(val, list):
        if rng is not None:
            s, e = _safe_range(len(val), rng)
            return val[s:e]
        j = index + len(val) if index < 0 else index
        return val[j] if 0 <= j < len(val) else None
    if isinstance(val, Grid):
        if rng is not None:
            s, e = _safe_range(len(val.rows), rng)
            return Grid(val.cols, val.rows[s:e], val.meta)
        j = index + len(val.rows) if index < 0 else index
        return val.rows[j] if 0 <= j < len(val.rows) else None
    if isinstance(val, str):
        s = bmp(val)
        if rng is not None:
            a, b = _safe_range(len(s), rng)
            return s[a:b]
        j = index + len(s) if index < 0 else index
        ch = ord(s[j]) if 0 <= j < len(s) else 0
        return None if ch <= 0 else num(ch)
    raise rt.EvalErr(f"Invalid val type: {type_name(val)}")


@axfn()
def first(val):
    if isinstance(val, Stream):
        for x in val.items():
            return x
        return None
    if isinstance(val, list):
        return val[0] if val else None
    if isinstance(val, Grid):
        return val.rows[0] if val.rows else None
    raise Unsupported(f"first on {type_name(val)}")


@axfn()
def last(val):
    if isinstance(val, Stream):
        r = None
        for x in val.items():
            r = x
        return r
    if isinstance(val, list):
        return val[-1] if val else None
    if isinstance(val, Grid):
        return val.rows[-1] if val.rows else None
    raise Unsupported(f"last on {type_name(val)}")


@axfn()
def has(val, name):
    if isinstance(val, Dict):
        return val.has(name)
    if isinstance(val, Grid):
        return val.col(name) is not None
    raise arg_err("has", val)


@axfn()
def missing(val, name):
    if isinstance(val, Dict):
        return not val.has(name)
    if isinstance(val, Grid):
        return val.col(name) is None
    raise arg_err("missing", val)


def _list_index(lst, x, off: int, rev: bool):
    n = len(lst)
    if n == 0:
        return None
    start = off + n if off < 0 else off
    if not rev:
        if start < 0 or start >= n:
            raise IndexErr(str(off))
        for i in range(start, n):
            if equals(lst[i], x):
                return num(i)
        return None
    if start < 0 or start >= n:
        raise IndexErr(str(off))
    for i in range(start, -1, -1):
        if equals(lst[i], x):
            return num(i)
    return None


@axfn()
def index(val, x, offset=Number(0.0)):
    off = to_int(offset)
    if isinstance(val, str):
        s = bmp(val)
        x = bmp(need(x, str, "Str"))
        i = off + len(s) if off < 0 else off
        if i < 0 or i > len(s):
            raise IndexErr(str(off))
        r = s.find(x, i)
        return None if r < 0 else num(r)
    if isinstance(val, list):
        return _list_index(val, x, off, False)
    raise arg_err("index", val)


@axfn()
def indexr(val, x, offset=Number(-1.0)):
    off = to_int(offset)
    if isinstance(val, str):
        s = bmp(val)
        x = bmp(need(x, str, "Str"))
        i = off + len(s) if off < 0 else off
        if i < 0:
            raise IndexErr(str(off))
        r = s.rfind(x, 0, i + len(x))
        return None if r < 0 else num(r)
    if isinstance(val, list):
        return _list_index(val, x, off, True)
    raise arg_err("indexr", val)


@axfn()
def contains(val, x):
    if isinstance(val, str):
        return need(x, str, "Str") in val
    if isinstance(val, list):
        return any(equals(v, x) for v in val)
    if isinstance(val, rt.Range):
        return val.contains(x)
    if isinstance(val, rt.DateSpan):
        if x is not None and type(x) is not dt.date:
            raise CastErr(f"{type_name(x)} cannot be cast to Date")
        return rt.compare(val.start, x) <= 0 and rt.compare(x, val.end) <= 0
    raise arg_err("contains", val)


@axfn()
def start(val):
    if isinstance(val, (rt.Range, rt.DateSpan)):
        return val.start
    raise Unsupported(f"start of {type_name(val)}")


@axfn()
def end(val):
    if isinstance(val, (rt.Range, rt.DateSpan)):
        return val.end
    raise Unsupported(f"end of {type_name(val)}")


@axfn()
def add(val, item):
    if isinstance(val, list):
        return val + [item]
    raise arg_err("add", val)


@axfn()
def addAll(val, items):
    if isinstance(val, list):
        return val + list(need(items, list, "List"))
    raise arg_err("addAll", val)


@axfn("set")
def set_(val, key, item):
    if isinstance(val, list):
        out = list(val)
        out[_norm_index(len(out), to_int(key))] = item
        return out
    if isinstance(val, Dict):
        return val.set(need(key, str, "Str"), item)
    raise arg_err("set", val)


@axfn()
def merge(a, b):
    a = need(a, Dict, "Dict")
    if b is None:
        return a
    return _dict_merge(a, need(b, Dict, "Dict"))


@axfn()
def insert(val, index, item):
    if isinstance(val, list):
        out = list(val)
        i = to_int(index)
        j = i + len(out) + 1 if i < 0 else i
        if j < 0 or j > len(out):
            raise IndexErr(str(i))
        out.insert(j, item)
        return out
    raise arg_err("insert", val)


@axfn()
def insertAll(val, index, items):
    if isinstance(val, list):
        out = list(val)
        i = to_int(index)
        j = i + len(out) + 1 if i < 0 else i
        if j < 0 or j > len(out):
            raise IndexErr(str(i))
        out[j:j] = need(items, list, "List")
        return out
    raise arg_err("insertAll", val)


@axfn()
def remove(val, key):
    if isinstance(val, list):
        out = list(val)
        del out[_norm_index(len(out), to_int(key))]
        return out
    if isinstance(val, Dict):
        return val.remove(need(key, str, "Str"))
    raise arg_err("remove", val)


# --- iteration ---------------------------------------------------------------------------


def _grid_iter(g: Grid):
    for i, r in enumerate(g.rows):
        yield r, num(i)


def _list_iter(lst):
    for i, v in enumerate(lst):
        yield v, num(i)


def _dict_iter(d: Dict):
    for k, v in d.items():
        yield check_refused(v), k


def _str_iter(s: str):
    for i, c in enumerate(bmp(s)):
        yield num(ord(c)), num(i)


def _range_ints(r: rt.Range):
    s, e = to_int(r.start), to_int(r.end)
    step = 1 if e >= s else -1
    return range(s, e + step, step)


def _pairs(val, fn_name: str, kinds=("grid", "dict", "list", "str", "range")):
    if isinstance(val, Grid) and "grid" in kinds:
        return _grid_iter(val)
    if isinstance(val, Dict) and "dict" in kinds:
        return _dict_iter(val)
    if isinstance(val, list) and "list" in kinds:
        return _list_iter(val)
    if isinstance(val, str) and "str" in kinds:
        return _str_iter(val)
    if isinstance(val, rt.Range) and "range" in kinds:
        if not isinstance(val.start, Number):
            raise Unsupported(f"{fn_name} over a range of {type_name(val.start)}")
        return ((num(i),) for i in _range_ints(val))
    raise arg_err(fn_name, val)


@axfn()
def each(val, fn):
    if isinstance(val, Stream):
        for x in val.items():
            call(fn, x)
        return
    for args in _pairs(val, "each"):
        call(fn, *args)
    return


@axfn()
def eachWhile(val, fn):
    if isinstance(val, Stream):
        for x in val.items():
            r = call(fn, x)
            if r is not None:
                return r
        return None
    for args in _pairs(val, "eachWhile"):
        r = call(fn, *args)
        if r is not None:
            return r
    return None


@axfn("map")
def map_(val, fn):
    if isinstance(val, Stream):
        return val.then(lambda src: (call(fn, x) for x in src), "map")
    if isinstance(val, Grid):
        return _grid_map(val, fn)
    if isinstance(val, Dict):
        jm = rt.JMap()  # Etc.dictMap
        for v, k in _dict_iter(val):
            jm.put(k, call(fn, v, k))
        return jm.to_dict()
    if isinstance(val, list):
        return [call(fn, v, i) for v, i in _list_iter(val)]
    if isinstance(val, rt.Range):
        return [call(fn, *a) for a in _pairs(val, "map")]
    raise arg_err("map", val)


def _grid_map(g: Grid, fn) -> Grid:
    """haystack Grid.map: each row maps to a Dict (null drops the row); an
    empty grid is returned as is; grid meta and old column meta are kept."""
    if not g.rows:
        return g
    rows = []
    for r, i in _grid_iter(g):
        x = call(fn, r, i)
        if x is None:
            continue
        if not isinstance(x, Dict):
            raise Unsupported(f"Grid.map of a {type_name(x)} (Haxall raises sys::Err)")
        rows.append(x)
    return _rebuild(g, rows)


def _rebuild(g: Grid, rows: list) -> Grid:
    names, seen = [], set()
    for r in rows:
        for k in r.keys():
            if k not in seen:
                seen.add(k)
                names.append(k)
    if not names:
        raise Unsupported("a grid with no columns (GridBuilder with no cols)")
    old = {c.name: c.meta for c in g.cols}
    return Grid([rt.Col(n, old.get(n, EMPTY)) for n in names], rows, g.meta)


@axfn()
def flatMap(val, fn):
    if isinstance(val, Stream):
        def gen(src):
            for x in src:
                r = call(fn, x)
                if r is None:
                    continue
                if isinstance(r, Grid):
                    r = r.rows
                if not isinstance(r, list):
                    raise rt.EvalErr("flatMap must return list")
                yield from r
        return val.then(gen, "flatMap")
    if isinstance(val, list):
        out = []
        for v, i in _list_iter(val):
            r = call(fn, v, i)
            out.extend(need(r, list, "List"))
        return out
    if isinstance(val, Grid):
        raise Unsupported("flatMap on a Grid")
    raise arg_err("flatMap", val)


@axfn()
def find(val, fn):
    if isinstance(val, Stream):
        for x in val.items():
            if truth(call(fn, x)):
                return x
        return None
    for args in _pairs(val, "findAll", ("grid", "dict", "list")):
        if truth(call(fn, *args)):
            return args[0]
    return None


@axfn()
def findAll(val, fn):
    if isinstance(val, Stream):
        return val.then(lambda src: (x for x in src if truth(call(fn, x))), "findAll")
    if isinstance(val, Grid):
        return Grid(val.cols, [r for r, i in _grid_iter(val) if truth(call(fn, r, i))], val.meta)
    if isinstance(val, list):
        return [v for v, i in _list_iter(val) if truth(call(fn, v, i))]
    if isinstance(val, Dict):
        jm = rt.JMap()  # Etc.dictFindAll
        for v, k in _dict_iter(val):
            if truth(call(fn, v, k)):
                jm.put(k, v)
        return jm.to_dict()
    raise arg_err("findAll", val)


@axfn("all")
def all_(val, fn):
    if isinstance(val, Stream):
        return all(truth(call(fn, x)) for x in val.items())
    return all(truth(call(fn, *a)) for a in _pairs(val, "any", ("grid", "list", "dict", "str")))


@axfn("any")
def any_(val, fn):
    if isinstance(val, Stream):
        return any(truth(call(fn, x)) for x in val.items())
    return any(truth(call(fn, *a)) for a in _pairs(val, "any", ("grid", "list", "dict", "str")))


@axfn()
def reduce(val, init, fn):
    if isinstance(val, Stream):
        acc = init
        for x in val.items():
            acc = call(fn, acc, x)
        return acc
    if isinstance(val, Grid):
        val = val.rows
    if isinstance(val, list):
        acc = init
        for i, x in enumerate(val):
            acc = call(fn, acc, x, num(i))
        return acc
    raise arg_err("reduce", val)


@axfn()
def unique(val, key=None):
    if isinstance(val, list):
        out = []
        for x in val:
            if not any(_hash_eq(x, y) for y in out):
                out.append(x)
        return out
    if isinstance(val, Grid):
        # Grid.unique(key as Obj[] ?: [key]): rows whose key cells (a list) were not seen
        keys = key if isinstance(key, list) else [key]
        cols = []
        for k in keys:
            if k is None:
                raise rt.NullErr("Coerce to non-null")
            if isinstance(k, rt.Col):
                k = k.name
            if not isinstance(k, str):
                raise ArgErr(f"Expected Col or Str col name, not '{type_name(k)}'")
            if val.col(k) is None:
                raise rt.UnknownNameErr(k)
            cols.append(k)
        seen: list = []
        rows = []
        for r in val.rows:
            cells = [r.get(c) for c in cols]
            if any(len(s_) == len(cells) and all(x is None and y is None or x is not None and y is not None
                                                  and _hash_eq(x, y) for x, y in zip(s_, cells)) for s_ in seen):
                continue
            seen.append(cells)
            rows.append(r)
        return Grid(val.cols, rows, val.meta)
    raise arg_err("unique", val)


def _hash_eq(a, b) -> bool:
    if isinstance(a, (Dict, Grid)) or isinstance(b, (Dict, Grid)):
        raise Unsupported("unique of dicts/grids (Fantom hash identity)")
    return equals(a, b)


@axfn()
def flatten(lst):
    lst = need(lst, list, "List")
    if not lst:
        return lst
    if all(isinstance(x, Grid) for x in lst):
        return _grid_flatten(lst)
    out = []

    def rec(xs):
        for x in xs:
            if isinstance(x, list):
                rec(x)
            else:
                out.append(x)
    rec(lst)
    return out


def _dict_merge(a: Dict, b: Dict | None) -> Dict:
    """Etc.dictMerge: b's tags into a (None, the remove marker, removes).
    Tag order: Etc.dictToMap of a (ordered when a is), as Haxall builds it."""
    if b is None:
        return a
    if a.is_empty():
        if not any(v is rt.REMOVE for _, v in b.items()):
            return b
        jm = b.to_map()  # Etc.dictRemoveAllWithVal
        for k, v in b.items():
            if v is rt.REMOVE:
                jm.remove(k)
        return jm.to_dict()
    if b.is_empty():
        return a
    jm = a.to_map()
    for k, v in b.items():
        if v is rt.REMOVE:
            jm.remove(k)
        else:
            jm.put(k, v)
    return jm.to_dict()


def _grid_flatten(grids: list) -> Grid:
    """Etc.gridFlatten."""
    if len(grids) == 1:
        return grids[0]
    meta = Dict({})
    cols: dict[str, Dict | None] = {}
    for g in grids:
        meta = _dict_merge(g.meta, meta)
        for c in g.cols:
            cols[c.name] = _dict_merge(c.meta, cols.get(c.name))
    rows = [Dict({k: v for k, v in r.items() if k in cols}) for g in grids for r in g.rows]
    return Grid([rt.Col(n, m) for n, m in cols.items()], rows, meta)


@axfn()
def times(times, fn):
    for i in range(to_int(times)):
        call(fn, num(i))


@axfn("call")
def call_(func, args=None):
    if args is None:
        args = []
    if not isinstance(func, Fn):
        if isinstance(func, str):
            from baler.axon.lib import FUNCS
            f = FUNCS.get(func)
            if f is None:
                raise Unsupported(f"call of a function by name: {func}")
            func = f
        else:
            raise CastErr(f"{type_name(func)} cannot be cast to Fn")
    return func(*need(args, list, "List"))


# --- folds ------------------------------------------------------------------------------------

class _FoldMark(str):
    """foldStart()/foldEnd(): Haxall compares them by identity (===), so a
    string with the same text is not one."""

    __slots__ = ()


FOLD_START = _FoldMark("__foldStart__")
FOLD_END = _FoldMark("__foldEnd__")
_UNDEF = object()


class Fold:
    """haystack Fold for Axon (axon=true)."""

    def __init__(self, kind: str):
        self.kind = kind
        self.mode = "first"
        self.unit = _UNDEF
        self.sum = 0.0
        self.count = 0
        self.min = self.max = None

    def add(self, val):
        if self.kind == "count":
            self.count += 1
            return
        if self.mode == "na":
            return
        if val is NA:
            self.mode = "na"
            return
        if not isinstance(val, Number):
            return
        if self.kind in ("min", "max", "spread"):
            if self.min is None and self.max is None:
                self.min = self.max = val
            else:
                self.min = n_min(val, self.min)
                self.max = n_max(val, self.max)
            self.mode = "ok"
            return
        if not math.isnan(val.val):
            self._add_unit(val.unit)
        self.sum += val.val
        self.count += 1
        self.mode = "ok"

    def _add_unit(self, u):
        if self.unit is _UNDEF:
            self.unit = u
        elif self.unit != u:
            self.unit = rt._plus_unit(self.unit, u)

    def finish(self):
        if self.kind == "count":
            return num(self.count)
        if self.mode == "first":
            return None
        if self.mode == "na":
            return NA
        if self.kind == "min":
            return self.min
        if self.kind == "max":
            return self.max
        if self.kind == "spread":
            return rt.n_minus(self.max, self.min)
        f = self.sum if self.kind == "sum" else self.sum / self.count
        if math.isnan(f):
            return Number(math.nan)
        if self.unit is _UNDEF:
            raise Unsupported("fold unit undefined")
        return Number(f, self.unit)


def n_min(a: Number, b: Number) -> Number:
    return a if rt.fcmp(a.val, b.val) <= 0 else b


def n_max(a: Number, b: Number) -> Number:
    return a if rt.fcmp(a.val, b.val) >= 0 else b


def _foldfn(kind):
    def f(val, acc):
        if val is FOLD_START:
            return Fold(kind)
        if val is FOLD_END:
            if acc is None:
                raise rt.NullErr("fold accumulator is null")
            if not isinstance(acc, Fold):
                raise CastErr(f"{type_name(acc)} cannot be cast to Fold")
            return acc.finish()
        if kind in ("min", "max") and not isinstance(acc, Fold):
            if val is None:
                return acc
            if acc is None:
                return val
            a, b = need(val, Number, "Number"), need(acc, Number, "Number")
            return n_min(a, b) if kind == "min" else n_max(a, b)
        if acc is None:
            raise rt.NullErr("fold accumulator is null")
        if not isinstance(acc, Fold):
            raise CastErr(f"{type_name(acc)} cannot be cast to Fold")
        if val is not None or kind == "count":
            acc.add(val)
        return acc
    f.__name__ = kind
    return f


for _k in ("count", "sum", "min", "max", "avg", "spread"):
    axfn(_k)(_foldfn(_k))


@axfn()
def foldStart():
    return FOLD_START


@axfn()
def foldEnd():
    return FOLD_END


def _fold_values(fn, values):
    r = call(fn, FOLD_START, None)
    for item in values:
        r = call(fn, item, r)
        if r is NA:
            return NA
    return call(fn, FOLD_END, r)


@axfn()
def fold(val, fn):
    if isinstance(val, Stream):
        return _fold_values(fn, val.items())
    if not isinstance(val, list):
        raise arg_err("fold", val)
    return _fold_values(fn, val)


@axfn()
def foldCol(grid, colName, fn):
    grid = need(grid, Grid, "Grid")
    if grid.col(colName) is None:
        raise UnknownNameErr(colName)
    return _fold_values(fn, (r.get(colName) for r in grid.rows))


from baler.axon.rt import UnknownNameErr

# --- singletons, dict basics -----------------------------------------------------------------


@axfn()
def marker():
    return MARKER


@axfn()
def none():
    return REMOVE


@axfn()
def removeMarker():
    return REMOVE


@axfn()
def na():
    return NA


@axfn()
def names(dict):
    return need(dict, Dict, "Dict").keys()


@axfn()
def vals(dict):
    return [check_refused(v) for v in need(dict, Dict, "Dict")._m.values()]


@axfn()
def trap(val, name):
    if isinstance(val, Dict):
        return rt.trap(val, name)
    if isinstance(val, rt.Ref):
        from baler.axon.lib.data import read_by_id
        rec = read_by_id(val, False)
        if rec is None:
            raise Unsupported(f"-> on a Ref with no record (@{val.id})")
        return rt.trap(rec, name)
    if val is None or isinstance(val, (bool, Number, str, list, Grid)):
        raise arg_err("trap", val)
    raise Unsupported(f"trap on {type_name(val)}")


# --- numbers -----------------------------------------------------------------------------------


@axfn()
def isOdd(val):
    return to_int(val) % 2 != 0


@axfn()
def isEven(val):
    return to_int(val) % 2 == 0


@axfn("abs")
def abs_(val):
    if val is None:
        return None
    v = need(val, Number, "Number")
    return v if v.val >= 0 else Number(-v.val, v.unit)


@axfn()
def isNaN(val):
    return isinstance(val, Number) and math.isnan(val.val)


@axfn()
def nan():
    return Number(math.nan)


@axfn()
def posInf():
    return Number(math.inf)


@axfn()
def negInf():
    return Number(-math.inf)


@axfn()
def clamp(val, min, max):
    v, lo, hi = need(val, Number, "Number"), need(min, Number, "Number"), need(max, Number, "Number")
    if (v.unit != lo.unit and lo.unit is not None) or (v.unit != hi.unit and hi.unit is not None):
        raise rt.UnitErr(f"clamp({rt.to_str(v)}, {rt.to_str(lo)}, {rt.to_str(hi)})")
    if rt.fcmp(v.val, lo.val) < 0:
        return lo if v.unit == lo.unit else Number(lo.val, v.unit)
    if rt.fcmp(v.val, hi.val) > 0:
        return hi if v.unit == hi.unit else Number(hi.val, v.unit)
    return v


# --- type checks ------------------------------------------------------------------------------

_TYPE_CHECKS = {
    "isNull": lambda v: v is None, "isNonNull": lambda v: v is not None,
    "isList": lambda v: isinstance(v, list), "isDict": lambda v: isinstance(v, Dict),
    "isGrid": lambda v: isinstance(v, Grid), "isBool": lambda v: isinstance(v, bool),
    "isNumber": lambda v: isinstance(v, Number), "isRef": lambda v: isinstance(v, rt.Ref),
    "isStr": lambda v: isinstance(v, str), "isUri": lambda v: isinstance(v, rt.Uri),
    "isDate": lambda v: type(v) is dt.date, "isTime": lambda v: isinstance(v, rt.Time),
    "isDateTime": lambda v: isinstance(v, rt.DateTime), "isFunc": lambda v: isinstance(v, Fn),
    "isDuration": lambda v: isinstance(v, Number) and rt.is_duration(v),
}
for _name, _f in _TYPE_CHECKS.items():
    def _mk(f, nm):
        def g(val):
            check_refused(val)
            return f(val)
        g.__name__ = nm
        return g
    axfn(_name)(_mk(_f, _name))


@axfn()
def isSpan(val):
    if isinstance(val, Dict | list | Number | str | bool) or val is None:
        return False
    raise Unsupported(f"isSpan of {type_name(val)}")


# --- strings ------------------------------------------------------------------------------------


@axfn()
def toStr(val):
    return rt.to_str(val)


@axfn()
def toList(val):
    if isinstance(val, list):
        return val
    if isinstance(val, Stream):
        raise Unsupported("toList of a stream")
    return [val]


def _ascii_upper(s: str) -> str:
    return "".join(chr(ord(c) & ~0x20) if "a" <= c <= "z" else c for c in s)


def _ascii_lower(s: str) -> str:
    return "".join(chr(ord(c) | 0x20) if "A" <= c <= "Z" else c for c in s)


@axfn()
def upper(val):
    if isinstance(val, str):
        return _ascii_upper(val)
    if isinstance(val, Number):
        i = to_int(val)
        up = i & ~0x20 if ord("a") <= i <= ord("z") else i
        return val if up == i else Number(float(up), val.unit)
    raise Unsupported(f"upper on {type_name(val)}")


@axfn()
def lower(val):
    if isinstance(val, str):
        return _ascii_lower(val)
    if isinstance(val, Number):
        i = to_int(val)
        lo = i | 0x20 if ord("A") <= i <= ord("Z") else i
        return val if lo == i else Number(float(lo), val.unit)
    raise Unsupported(f"lower on {type_name(val)}")


def _ch(n) -> int:
    return to_int(n)


@axfn()
def isSpace(num):
    return _ch(num) in (32, 9, 10, 13, 12)


@axfn()
def isAlpha(num):
    c = _ch(num)
    return 65 <= c <= 90 or 97 <= c <= 122


@axfn()
def isAlphaNum(num):
    c = _ch(num)
    return 65 <= c <= 90 or 97 <= c <= 122 or 48 <= c <= 57


@axfn()
def isUpper(num):
    return 65 <= _ch(num) <= 90


@axfn()
def isLower(num):
    return 97 <= _ch(num) <= 122


@axfn()
def isDigit(num, radix=Number(10.0)):
    c, r = _ch(num), to_int(radix)
    if r <= 10:
        return 48 <= c < 48 + r
    return 48 <= c <= 57 or 97 <= c < 97 + r - 10 or 65 <= c < 65 + r - 10


@axfn()
def toChar(num):
    c = _ch(num)
    if c > 0xFFFF or c < 0:
        raise Unsupported("toChar outside the BMP")
    return chr(c)


@axfn()
def split(val, sep=None, opts=None):
    s = need(val, str, "Str")
    if sep is None:
        return _splitws(s)
    if len(sep.encode("utf-16-le")) != 2:  # one Java char: a UTF-16 code unit
        raise ArgErr(f"Split string must be one char: {sep!r}")
    trim = opts is None or not need(opts, Dict, "Dict").has("noTrim")
    parts = s.split(sep)
    if trim:
        parts = [_jtrim(p) for p in parts]
    return parts


def _jtrim(s: str) -> str:
    i, j = 0, len(s)
    while i < j and s[i] <= " ":
        i += 1
    while j > i and s[j - 1] <= " ":
        j -= 1
    return s[i:j]


def _splitws(s: str) -> list[str]:
    toks = [t for t in _ws_tokens(s)]
    return toks or [""]


def _ws_tokens(s: str):
    cur, out, in_tok = [], [], False
    for c in s:
        if c <= " ":
            if in_tok:
                out.append("".join(cur))
                cur, in_tok = [], False
        else:
            cur.append(c)
            in_tok = True
    if in_tok:
        out.append("".join(cur))
    return out


@axfn()
def capitalize(val):
    s = need(val, str, "Str")
    return _ascii_upper(s[:1]) + s[1:] if s else s


@axfn()
def decapitalize(val):
    s = need(val, str, "Str")
    return _ascii_lower(s[:1]) + s[1:] if s else s


@axfn()
def trim(val):
    return _jtrim(need(val, str, "Str"))


@axfn()
def trimStart(val):
    s = need(val, str, "Str")
    i = 0
    while i < len(s) and s[i] <= " ":
        i += 1
    return s[i:]


@axfn()
def trimEnd(val):
    s = need(val, str, "Str")
    j = len(s)
    while j > 0 and s[j - 1] <= " ":
        j -= 1
    return s[:j]


@axfn()
def startsWith(val, sub):
    return need(val, str, "Str").startswith(need(sub, str, "Str"))


@axfn()
def endsWith(val, sub):
    return need(val, str, "Str").endswith(need(sub, str, "Str"))


@axfn()
def replace(val, from_, to):
    s = need(val, str, "Str")
    f = need(from_, str, "Str")
    if not s:
        return s
    if not f:
        raise Unsupported("replace of an empty string")
    return s.replace(f, need(to, str, "Str"))


@axfn()
def padl(val, width, char=" "):
    s = bmp(need(val, str, "Str"))
    w = to_int(width)
    return s if len(s) >= w else char[0] * (w - len(s)) + s


@axfn()
def padr(val, width, char=" "):
    s = bmp(need(val, str, "Str"))
    w = to_int(width)
    return s if len(s) >= w else s + char[0] * (w - len(s))


@axfn()
def concat(lst, sep=""):
    return need(sep, str, "Str").join(rt.to_str(x) for x in need(lst, list, "List"))


@axfn()
def toHex(val):
    i = to_int(val)
    return format(i & (2**64 - 1), "x") if i < 0 else format(i, "x")


@axfn()
def toRadix(val, radix, width=None):
    i, r = to_int(val), to_int(radix)
    if i < 0:
        raise Unsupported("toRadix of a negative number")
    digits = "0123456789abcdefghijklmnopqrstuvwxyz"
    s = ""
    while True:
        s = digits[i % r] + s
        i //= r
        if i == 0:
            break
    if width is not None:
        s = s.rjust(to_int(width), "0")
    return s


# --- sorting -------------------------------------------------------------------------------------


def _sort(val, sorter, ascending: bool):
    if isinstance(val, list):
        if sorter is None:
            key = functools.cmp_to_key(rt.compare)
        elif isinstance(sorter, Fn):
            key = functools.cmp_to_key(lambda a, b: to_int(call(sorter, a, b)))
        else:
            raise arg_err("sort", val)
        return sorted(val, key=key, reverse=False) if ascending else _sortr(val, key)
    if isinstance(val, Grid):
        if isinstance(sorter, str):
            col = sorter
            if val.col(col) is None:
                raise UnknownNameErr(col)
            key = functools.cmp_to_key(lambda a, b: rt.compare(a.get(col), b.get(col)))
        elif isinstance(sorter, Fn):
            key = functools.cmp_to_key(lambda a, b: to_int(call(sorter, a, b)))
        else:
            raise arg_err("sort", val)
        rows = sorted(val.rows, key=key) if ascending else _sortr(val.rows, key)
        return Grid(val.cols, rows, val.meta)
    raise arg_err("sort", val)


def _sortr(items, key):
    # Fantom sortr: a stable sort with the comparator reversed
    return sorted(items, key=lambda x: _Rev(key(x)))


class _Rev:
    __slots__ = ("k",)

    def __init__(self, k):
        self.k = k

    def __lt__(self, o):
        return o.k < self.k


@axfn()
def sort(val, sorter=None):
    return _sort(val, sorter, True)


@axfn()
def sortr(val, sorter=None):
    return _sort(val, sorter, False)


# --- streams ---------------------------------------------------------------------------------------


class Stream:
    """An Axon stream: a source and the stages after it, run by a terminal
    function (collect, fold, first, ...).  Stages are generators, so items
    flow one at a time as in Haxall's push streams."""

    def __init__(self, source, stages=(), grid=None):
        self.source = source  # () -> iterator
        self.stages = list(stages)
        self.grid = grid  # the source grid, for collect's grid inference

    def then(self, stage, name):
        return Stream(self.source, self.stages + [stage], self.grid)

    def items(self):
        it = self.source()
        for st in self.stages:
            it = st(it)
        return it


@axfn()
def stream(val):
    if isinstance(val, Grid):
        return Stream(lambda: iter(val.rows), grid=val)
    if isinstance(val, list):
        return Stream(lambda: iter(val))
    if isinstance(val, rt.Range):
        if not isinstance(val.start, Number):
            raise arg_err("stream", val)
        return Stream(lambda: (num(i) for i in _range_ints(val)))
    raise arg_err("stream", val)


@axfn()
def collect(stream, to=None):
    if not isinstance(stream, Stream):
        raise CastErr(f"{type_name(stream)} cannot be cast to MStream")
    to_grid = stream.grid is not None
    if to is not None:
        # TerminalStreams switches on to.name; a compiled lambda's Python name is not
        # Haxall's lambda name (`toList: (s) => 1` is named toList there): refused
        if isinstance(to, Fn) and not to.native:
            raise Unsupported("collect with a user function (Haxall goes by the function's name)")
        if not isinstance(to, Fn) or to.name not in ("toGrid", "toList") or _FUNCS().get(to.name) is not to:
            raise rt.EvalErr(f"Unsupported collect func: {getattr(to, 'name', to)}")
        to_grid = to.name == "toGrid"
    items = list(stream.items())
    if not to_grid:
        return items
    cols: list[str] = []
    meta = EMPTY
    col_meta = {}
    if stream.grid is not None:
        meta = stream.grid.meta
        for c in stream.grid.cols:
            cols.append(c.name)
            if not c.meta.is_empty():
                col_meta[c.name] = c.meta
    seen = set(cols)
    rows = []
    for d in items:
        row = d if isinstance(d, Dict) else Dict({"val": d})
        for k in row.keys():
            if k not in seen:
                seen.add(k)
                cols.append(k)
        rows.append(row)
    return Grid([rt.Col(n, col_meta.get(n, EMPTY)) for n in cols], rows, meta)


@axfn()
def limit(stream, limit):
    n = to_int(limit)

    def gen(src):
        c = 0
        for x in src:
            c += 1
            if c > n:
                return
            yield x
    return need(stream, Stream, "MStream").then(gen, "limit")


@axfn()
def skip(stream, count):
    c = to_int(count)
    if c <= 0:
        return stream

    def gen(src):
        seen = 0
        for x in src:
            if seen >= c:
                yield x
            seen += 1
    return need(stream, Stream, "MStream").then(gen, "skip")


# --- grids (basic) ---------------------------------------------------------------------------


@axfn()
def toGrid(val, meta=None):
    m = EMPTY if meta is None else need(meta, Dict, "Dict")
    if isinstance(val, Grid):
        return val
    if isinstance(val, Dict):
        return _dict_grid(m, val)
    if isinstance(val, list):
        if all(isinstance(x, Dict) for x in val):
            return _dicts_grid(m, val)
        return Grid([rt.Col("val")], [Dict({"val": _cell(v)}) for v in val], m)
    return Grid([rt.Col("val")], [Dict({"val": _cell(val)})], m)


def _cell(v):
    if v is None or rt.kind(v) is not None:
        return v
    raise Unsupported(f"grid cell of {type_name(v)} (XStr encoding)")


def _empty_grid(meta: Dict) -> Grid:
    if meta.is_empty():
        return Grid([rt.Col("empty")], [], meta)
    return Grid([rt.Col("empty")], [], meta)


def _dict_grid(meta: Dict, row: Dict) -> Grid:
    if row.is_empty():
        return _empty_grid(meta)
    names = (["id"] if row.has("id") else []) + [k for k in row.keys() if k not in ("id", "mod")] + \
        (["mod"] if row.has("mod") else [])
    return Grid([rt.Col(n) for n in names], [row], meta)


def dicts_names(dicts) -> list[str]:
    """Etc.dictsNames: the other names sorted (Java String order), then id,
    def and name in front and mod at the end."""
    names, has = set(), {"id": False, "def": False, "name": False, "mod": False}
    for d in dicts:
        if d is None:
            continue
        for k in d.keys():
            if k in has:
                has[k] = True
            else:
                names.add(k)
    head = [k for k in ("id", "def", "name") if has[k]]
    return head + sorted(names, key=lambda k: k.encode("utf-16-be")) + (["mod"] if has["mod"] else [])


def _dicts_grid(meta: Dict, rows: list) -> Grid:
    if not rows:
        return _empty_grid(meta)
    if len(rows) == 1 and rows[0] is not None:
        return _dict_grid(meta, rows[0])
    names = dicts_names(rows)
    if not names:
        return _empty_grid(meta)
    return Grid([rt.Col(n) for n in names], [r if r is not None else EMPTY for r in rows], meta)


@axfn()
def colNames(grid):
    return need(grid, Grid, "Grid").col_names()


@axfn()
def colToList(grid, col):
    g = need(grid, Grid, "Grid")
    name = col.name if isinstance(col, rt.Col) else col
    if g.col(name) is None:
        raise UnknownNameErr(name)
    return [r.get(name) for r in g.rows]


@axfn()
def isTagName(n):
    s = need(n, str, "Str")
    if not s or not ("a" <= s[0] <= "z"):
        return False
    return all(c.isascii() and (c.isalnum() or c == "_") for c in s)


def _FUNCS():
    from baler.axon.lib import FUNCS

    return FUNCS
