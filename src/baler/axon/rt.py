"""The Axon runtime: values, operators and functions-as-values, with Axon's
semantics where they differ from Python's.

Generated code (baler.axon.compiler) calls into this module as `op.<name>`
for operators and language constructs, and into baler.axon.lib as
`ax.<name>` for Axon's functions.  Semantics follow Haxall 4.0.6's
evaluator (src/core/axon/fan/ast/Operators.fan, Fn.fan, AxonContext.fan),
its haystack types (Number.fan; dicts: Etc.fan, DictUtil.fan, xeto Dict.fan,
xetom MEnv.fan) (Copyright (c) 2009-2025, SkyFoundry LLC, Brian Frank;
Academic Free License 3.0) and Fantom 1.0.83's sys types (FanFloat.java,
Map.java; Copyright (c) Brian Frank and Andy Frank, Academic Free License
3.0); behaviour was checked against the haxall:side image where the source
left a doubt.  Java's HashMap iteration order and Double.toString follow
their documented behaviour (no JDK code).

NEVER WRONG: where this module is not sure it reproduces Axon, it raises
`Unsupported` (a NotImplementedError) rather than return a value.
"""

from __future__ import annotations

import contextvars
import datetime as dt
import inspect
import math
import threading
from contextlib import contextmanager
from functools import lru_cache

from baler.axon import units as U

# --- errors --------------------------------------------------------------------
from baler.axon.values import (
    MARKER,
    NA,
    REMOVE,
    DateSpan,
    Number,
    Ref,
    Symbol,
    Time,
    Unsupported,
    Uri,
    _Singleton,
)
from baler.axon.values import date_str as _date_str


class AxonErr(Exception):
    """An error Axon itself raises.  `fantom` is the Fantom error type Haxall
    raises (the cause type Haxall's tests check)."""

    fantom = "sys::Err"

    def __init__(self, msg: str = "", exact: bool = False):
        super().__init__(msg)
        self.msg = msg
        self.exact = exact  # the message is Haxall's, word for word


def _err(name: str, fantom: str):
    return type(name, (AxonErr,), {"fantom": fantom})


EvalErr = _err("EvalErr", "axon::EvalErr")
CastErr = _err("CastErr", "sys::CastErr")
NullErr = _err("NullErr", "sys::NullErr")
ArgErr = _err("ArgErr", "sys::ArgErr")
IndexErr = _err("IndexErr", "sys::IndexErr")
ParseErr = _err("ParseErr", "sys::ParseErr")
UnsupportedErr = _err("UnsupportedErr", "sys::UnsupportedErr")
ReadonlyErr = _err("ReadonlyErr", "sys::ReadonlyErr")
UnitErr = _err("UnitErr", "haystack::UnitErr")
UnknownNameErr = _err("UnknownNameErr", "xeto::UnknownNameErr")
UnknownRecErr = _err("UnknownRecErr", "haystack::UnknownRecErr")
UnknownFuncErr = _err("UnknownFuncErr", "axon::UnknownFuncErr")
UnknownSlotErr = _err("UnknownSlotErr", "sys::UnknownSlotErr")
Err = _err("Err", "sys::Err")
CoerceErr = _err("CoerceErr", "haystack::CoerceErr")


class ThrowErr(AxonErr):
    """Axon's `throw`: carries the thrown dict."""

    fantom = "axon::ThrowErr"

    def __init__(self, meta: Dict):
        super().__init__(meta.get("dis") or "", exact=True)
        self.meta = meta


class Refused:
    """A value baler.axon cannot reproduce (e.g. Haxall's error trace text).
    Using it in any way raises Unsupported."""

    __slots__ = ("why",)

    def __init__(self, why: str):
        self.why = why

    def _no(self, *a, **k):
        raise Unsupported(self.why)

    __eq__ = __lt__ = __le__ = __gt__ = __ge__ = __str__ = __iter__ = __len__ = __bool__ = _no
    __hash__ = None  # type: ignore[assignment]

    def __repr__(self):
        return f"Refused({self.why!r})"


def check_refused(v):
    if isinstance(v, Refused):
        raise Unsupported(v.why)
    return v


# --- time zones and DateTime -------------------------------------------------------


@lru_cache(maxsize=1)
def _tz_names() -> dict[str, str]:
    """Haystack time zone name (the city, "New_York") -> IANA key."""
    import zoneinfo

    out: dict[str, str] = {}
    keys = sorted(zoneinfo.available_timezones(), key=lambda k: (k.count("/") == 0, k))
    for k in keys:
        if k.startswith(("posix/", "right/")):
            continue
        city = k.rsplit("/", 1)[-1]
        if k.startswith("Etc/") or "/" in k:
            out.setdefault(city, k)
    out["UTC"] = "Etc/UTC"
    return out


def tz_info(name: str):
    import zoneinfo

    return zoneinfo.ZoneInfo(_tz_key(name))


def _tz_key(name: str) -> str:
    if name in ("Rel", "Etc/Rel"):
        # Fantom's relative zone (offset 0, named "Rel"): not reproduced
        raise Unsupported("the Rel time zone")
    key = _tz_names().get(name)
    if key is None and isinstance(name, str) and "/" in name and _tz_names().get(name.rsplit("/", 1)[-1]) == name:
        key = name
    if key is None:
        raise ParseErr(f"TimeZone not found: {name}")
    return key


def tz_name(name: str) -> str:
    """Fantom TimeZone.fromStr(name).name: the city name."""
    return tz_name_of(_tz_key(name))


def tz_name_of(key: str) -> str:
    return "UTC" if key in ("UTC", "Etc/UTC") else key.rsplit("/", 1)[-1]


DEFAULT_TZ = "UTC"  # TimeZone.cur in the haxall:side image (now().tz is "UTC")

# Locale.cur: unset by default, so that locale-dependent results (month and
# weekday names, default patterns, number symbols) are refused rather than
# guessed; only "en-US" (Haxall's locale in the haxall:side image, from the
# JVM's default) is reproduced
_LOCALE: contextvars.ContextVar = contextvars.ContextVar("baler_axon_locale", default=None)


@contextmanager
def use_locale(name: str | None):
    tok = _LOCALE.set(name)
    try:
        yield
    finally:
        _LOCALE.reset(tok)


def locale(why: str) -> str:
    """The current locale for something that depends on it (`why`)."""
    cur = _LOCALE.get()
    if cur is None:
        raise Unsupported(f"{why} depends on the locale, and none is set (baler.axon.rt.use_locale)")
    if cur != "en-US":
        raise Unsupported(f"{why} in locale {cur!r} (only 'en-US' is reproduced)")
    return cur


class DateTime:
    """A Haystack DateTime: an instant in a named time zone.  Equality and
    ordering are by instant only (Fantom's DateTime.equals compares ticks)."""

    __slots__ = ("dt", "tz")

    def __init__(self, d: dt.datetime, tz: str):
        if d.tzinfo is None:
            raise ValueError("DateTime needs an aware datetime")
        self.dt = d.astimezone(tz_info(tz))
        self.tz = tz

    # Python compares and subtracts two datetimes that share a tzinfo by wall
    # time: every instant computation goes through UTC
    def utc(self) -> dt.datetime:
        return self.dt.astimezone(dt.timezone.utc)

    def __eq__(self, o):
        return isinstance(o, DateTime) and self.utc() == o.utc()

    def __hash__(self):
        return hash(self.utc())

    def __lt__(self, o):
        return self.utc() < o.utc()

    def date(self) -> dt.date:
        return self.dt.date()

    def time(self) -> Time:
        d = self.dt
        return Time(d.hour, d.minute, d.second, d.microsecond * 1000)

    def to_str(self) -> str:
        d = self.dt
        s = _date_str(d.date()) + d.strftime("T%H:%M:%S")
        if d.microsecond:
            s += "." + f"{d.microsecond:06d}".rstrip("0")
        off = d.utcoffset()
        if off == dt.timedelta(0):  # DateTimeStr.java: an offset of 0 is "Z" in any zone
            s += "Z"
        else:
            tot = int(off.total_seconds())
            sign = "-" if tot < 0 else "+"
            tot = abs(tot)
            s += f"{sign}{tot // 3600:02d}:{tot % 3600 // 60:02d}"
        return s + " " + self.tz

    def __repr__(self):
        return f"DateTime({self.to_str()!r})"


# --- Dict ---------------------------------------------------------------------------


@lru_cache(maxsize=4096)
def java_hash(s: str) -> int:
    """java.lang.String.hashCode (over UTF-16 code units), as an unsigned 32-bit int."""
    b = s.encode("utf-16-le")
    h = 0
    for i in range(0, len(b), 2):
        h = (31 * h + (b[i] | b[i + 1] << 8)) & 0xFFFFFFFF
    return h


class JMap:
    """A Fantom Str:Obj? map: a java.util.HashMap (iteration order by hash
    bucket, then insertion order within a bucket) or, when `ordered`, a
    LinkedHashMap (insertion order).  Haxall builds most derived dicts from
    such a map (haystack::Etc), so their tag order is the HashMap's.
    Written from HashMap's documented layout - table size a power of two
    (16, or the initial capacity rounded up), doubling past the 3/4 load
    factor - and, beyond the documentation, OpenJDK implementation
    behaviour (observed, no JDK code copied): bucket (h ^ h>>>16) & (size-1),
    and a bucket reaching 9 entries doubles a table under 64 (in a larger
    table it becomes a tree: refused)."""

    __slots__ = ("cap", "m", "ordered")

    def __init__(self, ordered: bool = False, capacity: int | None = None):
        self.m: dict = {}
        self.ordered = ordered
        cap = 16 if capacity is None else 1
        while cap < (capacity or 0):
            cap *= 2
        self.cap = cap

    def _bucket(self, k: str) -> int:
        h = java_hash(k)
        return (h ^ (h >> 16)) & (self.cap - 1)

    def put(self, k: str, v):
        if k in self.m:
            self.m[k] = v
            return
        self.m[k] = v
        if not self.ordered:
            b = self._bucket(k)
            if sum(1 for x in self.m if self._bucket(x) == b) >= 9:
                if self.cap >= 64:
                    raise Unsupported("a Java HashMap bucket turned into a tree (tag order not reproduced)")
                self.cap *= 2
        if len(self.m) > self.cap * 3 // 4:
            self.cap *= 2

    def remove(self, k: str):
        self.m.pop(k, None)

    def keys(self) -> list:
        if self.ordered:
            return list(self.m)
        idx = {k: i for i, k in enumerate(self.m)}
        return sorted(self.m, key=lambda k: (self._bucket(k), idx[k]))

    def to_dict(self) -> Dict:
        """Etc.makeDict / Etc.dictFromMap: up to 6 tags a Dict1..Dict6 (ordered)
        in the map's order; more a MapDict, whose const field holds the map's
        toImmutable copy (a new HashMap sized 2n+3, filled in iteration order)."""
        keys = self.keys()
        if len(self.m) > 6 and not self.ordered:
            cp = JMap(False, len(self.m) * 2 + 3)
            for k in keys:
                cp.put(k, self.m[k])
            keys = cp.keys()
        d = Dict({k: self.m[k] for k in keys})
        d._ord = len(self.m) <= 6 or self.ordered
        return d

    @staticmethod
    def of(d: Dict, ordered: bool = False) -> JMap:
        jm = JMap(ordered)
        for k, v in d._m.items():
            jm.put(k, v)
        return jm


class Dict:
    """A Haystack Dict: immutable, ordered; a null value is no tag at all.
    `==` between two Dicts is identity, as in Haxall ({a:1} == {a:1} is
    false); `same` compares by value (for tests and the harness).

    Tag order is Haxall's: a literal keeps its order; a dict Haxall derives
    through a Java HashMap (map, findAll, set, remove, merge, caught errors)
    gets that map's order (JMap).  `_ord` is Haxall's Dict.isOrdered, which
    decides whether Etc.dictToMap keeps the order; `_row` marks a grid row
    (haystack::Row: not ordered, but Etc.dictSet keeps its order)."""

    __slots__ = ("_m", "_ord", "_row")

    def __init__(self, m=None):
        src = m._m if isinstance(m, Dict) else (m or {})
        self._m = {k: v for k, v in src.items() if v is not None}
        self._ord = True
        self._row = False

    def get(self, name, default=None):
        v = self._m.get(name)
        return default if v is None else v

    def has(self, name) -> bool:
        return name in self._m

    def __contains__(self, name):
        return name in self._m

    def keys(self):
        return list(self._m)

    def items(self):
        return list(self._m.items())

    def __len__(self):
        return len(self._m)

    def is_empty(self):
        return not self._m

    def set(self, name, val) -> Dict:
        """Etc.dictSet (a null value: Etc.dictRemove)."""
        if val is None:
            return self.remove(name)
        if not self._m:
            return Dict({name: val})
        jm = JMap.of(self, ordered=self._row)
        jm.put(name, val)
        return jm.to_dict()

    def remove(self, name) -> Dict:
        """Etc.dictRemove."""
        if name not in self._m:
            return self
        jm = JMap.of(self)
        jm.remove(name)
        return jm.to_dict()

    def to_map(self) -> JMap:
        """Etc.dictToMap: ordered when the dict is."""
        return JMap.of(self, ordered=self._ord)

    def same(self, o) -> bool:
        return isinstance(o, Dict) and self._m.keys() == o._m.keys() and all(
            same(v, o._m[k]) for k, v in self._m.items())

    def __repr__(self):
        return f"Dict({self._m!r})"


EMPTY = Dict()


def same(a, b) -> bool:
    """Value equality (Dicts and Grids by content) - for tests, not Axon's ==."""
    if isinstance(a, Dict):
        return a.same(b)
    if isinstance(a, list):
        return isinstance(b, list) and len(a) == len(b) and all(same(x, y) for x, y in zip(a, b))
    if isinstance(a, Grid):
        return isinstance(b, Grid) and a.meta.same(b.meta) and len(a.cols) == len(b.cols) and all(
            x.name == y.name and x.meta.same(y.meta) for x, y in zip(a.cols, b.cols)) and len(a.rows) == len(
            b.rows) and all(same(x, y) for x, y in zip(a.rows, b.rows))
    if isinstance(a, Fn):
        return a is b
    return equals(a, b)


# --- Grid -------------------------------------------------------------------------


class Col:
    __slots__ = ("meta", "name")

    def __init__(self, name: str, meta: Dict = EMPTY):
        self.name, self.meta = name, meta

    def __repr__(self):
        return f"Col({self.name!r})"


def _as_row(r: Dict, names: list) -> Dict:
    """A grid row (haystack::Row): its tags in column order, not ordered for
    Etc.dictToMap.  Tags outside the columns (none in Haxall) stay, last."""
    if r._row and list(r._m) == [n for n in names if n in r._m]:
        return r
    d = Dict.__new__(Dict)
    m = {n: r._m[n] for n in names if n in r._m}
    if len(m) != len(r._m):
        m.update((k, v) for k, v in r._m.items() if k not in m)
    d._m, d._ord, d._row = m, False, True
    return d


class Grid:
    """A Haystack Grid: meta, columns (each with meta) and rows (Dicts)."""

    __slots__ = ("cols", "meta", "rows")

    def __init__(self, cols: list[Col], rows: list[Dict], meta: Dict = EMPTY):
        self.meta, self.cols = meta, cols
        names = [c.name for c in cols]
        self.rows = [_as_row(r, names) for r in rows]

    @staticmethod
    def from_rows(rows: list[Dict], meta: Dict = EMPTY) -> Grid:
        names: list[str] = []
        seen = set()
        for r in rows:
            for k in r.keys():
                if k not in seen:
                    seen.add(k)
                    names.append(k)
        return Grid([Col(n) for n in names], [r if isinstance(r, Dict) else Dict(r) for r in rows], meta)

    def col(self, name: str) -> Col | None:
        for c in self.cols:
            if c.name == name:
                return c
        return None

    def col_names(self) -> list[str]:
        return [c.name for c in self.cols]

    def __len__(self):
        return len(self.rows)

    def __repr__(self):
        return f"Grid({self.col_names()}, {len(self.rows)} rows)"


# --- functions as values ------------------------------------------------------------


class Fn:
    """An Axon function value.  Calling it follows Haxall's Fn.callx: missing
    trailing arguments take their defaults, too few is an error, extra ones
    are ignored."""

    __slots__ = ("arity", "f", "name", "native", "required")

    def __init__(self, f, name: str | None = None, native: bool = False):
        self.f = f
        self.name = name or getattr(f, "__name__", "fn")
        params = [p for p in inspect.signature(f).parameters.values()
                  if p.kind in (p.POSITIONAL_ONLY, p.POSITIONAL_OR_KEYWORD)]
        self.arity = len(params)
        self.required = sum(1 for p in params if p.default is p.empty)
        self.native = native

    def __call__(self, *args):
        if len(args) > self.arity:
            args = args[: self.arity]
        if len(args) < self.required:
            if self.native:
                raise ArgErr(f"Too few arguments: {len(args)} < {self.required}")
            raise EvalErr(f"Invalid number of args {len(args)}, expected {self.arity}", exact=True)
        try:
            return self.f(*args)
        except RecursionError:
            # Haxall overflows its JVM stack at its own depth (an EvalErr a try
            # catches); neither that depth nor the error is reproduced
            raise Unsupported("recursion deeper than the Python stack allows (Haxall's stack depth and its "
                              "StackOverflow error are not reproduced)") from None

    def __repr__(self):
        return f"Fn({self.name})"


def func(f) -> Fn:
    """Decorator for a compiled Axon lambda."""
    return Fn(f)


class _NoVar:
    def __repr__(self):
        return "NOVAR"


NOVAR = _NoVar()  # a variable lookup that found no bound variable


def unknown_var(name: str, func_too: bool = False):
    """No frame has the variable: Haxall resolves the name as a top-level
    function, raising Unknown symbol when there is none."""
    if func_too:
        raise Unsupported(f"'{name}' is read when no frame has that variable; Haxall then resolves the function "
                          f"of that name")
    raise EvalErr(f"Unknown symbol '{name}'", exact=True)


def var_refused(name: str, why: str):
    raise Unsupported(f"variable '{name}' is not bound in the frame the closure sees, and {why} "
                      f"(Haxall's call-stack lookup is not reproduced here)")


def root_var(getter, name: str, func_too: bool, what: str = "read"):
    """The root frame's variable (Haxall: the root frame is visible to every function)."""
    try:
        return getter()
    except NameError:
        return unknown_var(name, func_too)


def root_set(getter, setter, name: str, val):
    try:
        getter()
    except NameError:
        unknown_var(name)
    setter(val)
    return val


class Frames:
    """The live call frames of one Axon function whose variables an inner
    function reads or assigns.

    Haxall (AxonContext.varFrame) looks a variable up on the call stack: the
    most recent live frame of a lexically enclosing function that has it.  A
    Python closure instead keeps the frame it was created in.  The two agree
    when that frame is the most recent live frame of its function; `live`
    checks that before each such read or assignment.  When the function has
    no live frame, Haxall raises "Unknown symbol" (or, for a name that is
    also a function, resolves the function: refused here); when a newer
    frame of it is live (recursion), Haxall reads that frame: refused.  One
    stack per thread (a call stack is a thread's)."""

    def __init__(self):
        self._local = threading.local()

    @property
    def stack(self) -> list:
        st = getattr(self._local, "stack", None)
        if st is None:
            st = self._local.stack = []
        return st

    def enter(self):
        tok = object()
        self.stack.append(tok)
        return tok

    def exit(self, tok):
        # frames end in LIFO order; a frame torn down by an exception still pops itself
        if self.stack and self.stack[-1] is tok:
            self.stack.pop()
        else:
            self.stack.remove(tok)

    def live(self, tok, name: str) -> bool:
        """True when the frame `tok` is its function's most recent live one;
        False when the function has no live frame (the lookup goes on: see
        Compiler.fallback)."""
        if self.stack and self.stack[-1] is tok:
            return True
        if not self.stack:
            return False
        raise Unsupported(f"a closure uses '{name}' while a newer call of its defining function is live; "
                          f"Haxall uses that call's variable")


def call(f, *args):
    """Call a value as a function (`f(x)` where f is a variable)."""
    if isinstance(f, Fn):
        return f(*args)
    raise EvalErr(f"Not a function: {type_name(f)}")


# --- kinds ----------------------------------------------------------------------------


def type_name(v) -> str:
    if v is None:
        return "null"
    for t, n in ((bool, "Bool"), (Number, "Number"), (str, "Str"), (Ref, "Ref"), (Uri, "Uri"),
                 (DateTime, "DateTime"), (Time, "Time"), (Dict, "Dict"), (list, "List"), (Grid, "Grid"),
                 (Symbol, "Symbol"), (Fn, "Func"), (DateSpan, "DateSpan"), (Span, "Span"), (Range, "ObjRange")):
        if isinstance(v, t):
            return n
    if isinstance(v, dt.date):
        return "Date"
    if v is MARKER:
        return "Marker"
    if v is NA:
        return "NA"
    if v is REMOVE:
        return "Remove"
    return getattr(type(v), "AXON_TYPE", type(v).__name__)


def kind(v) -> str | None:
    """Haystack kind name, or None for a non-Haystack value."""
    k = type_name(v)
    return k if k in ("Bool", "Number", "Str", "Ref", "Uri", "DateTime", "Time", "Date", "Dict", "List", "Grid",
                      "Symbol", "Marker", "NA", "Remove") else None


# --- Number arithmetic (haystack::Number) ------------------------------------------------

_DUR = {"nanosecond": 1e-9, "microsecond": 1e-6, "millisecond": 1e-3, "second": 1.0, "minute": 60.0,
        "hour": 3600.0, "day": 86400.0, "week": 604800.0, "julian_month": 30 * 86400.0, "year": 365 * 86400.0}


def special(text: str, unit: str | None = None) -> Number:
    """INF, -INF and NaN literals."""
    return Number(float(text), unit)


def num(v: float, unit: str | None = None) -> Number:
    return Number(float(v), unit)


def unit_of(sym: str | None) -> U.Unit | None:
    return U.find(sym)


def _plus_unit(a, b, op="+"):
    if b is None:
        return a
    if a is None:
        return b
    if a == b:
        return a
    if {a, b} == {"°F", "Δ°F"}:
        return "°F"
    if {a, b} == {"°C", "Δ°C"}:
        return "°C"
    raise UnitErr(f"{a} {op} {b}")


def _minus_unit(a, b):
    if b is None:
        return a
    if a is None:
        return b
    if a == "°F" and b == "°F":
        return "Δ°F"
    if a == "°C" and b == "°C":
        return "Δ°C"
    if a == "°F" and b == "Δ°F":
        return "°F"
    if a == "°C" and b == "Δ°C":
        return "°C"
    if a == b:
        return a
    raise UnitErr(f"{a} - {b}")


def _define_unit(a: str, sym: str, b: str) -> str:
    s = (a if a.startswith("_") else "_" + a) + sym + (b.removeprefix("_"))
    U.find(s)  # defines it, as Unit.define does
    return s


def _mult_unit(a, b):
    if b is None:
        return a
    if a is None:
        return b
    try:
        return U.mult(unit_of(a), unit_of(b)).symbol
    except U.UnitMathError:
        return _define_unit(a, "_", b)


def _div_unit(a, b):
    if b is None:
        return a
    if a is None:
        return b
    try:
        return U.div(unit_of(a), unit_of(b)).symbol
    except U.UnitMathError:
        return _define_unit(a, "/", b)


def n_plus(a: Number, b: Number) -> Number:
    return Number(a.val + b.val, _plus_unit(a.unit, b.unit))


def n_minus(a: Number, b: Number) -> Number:
    return Number(a.val - b.val, _minus_unit(a.unit, b.unit))


def n_mult(a: Number, b: Number) -> Number:
    return Number(a.val * b.val, _mult_unit(a.unit, b.unit))


def _fdiv(x: float, y: float) -> float:
    if y == 0.0:
        if x == 0.0 or math.isnan(x):
            return math.nan
        return math.copysign(math.inf, x) * (math.copysign(1.0, y))
    return x / y


def n_div(a: Number, b: Number) -> Number:
    return Number(_fdiv(a.val, b.val), _div_unit(a.unit, b.unit))


def fcmp(a: float, b: float) -> int:
    """Fantom Float.compare: NaN equals NaN and sorts first."""
    if math.isnan(a):
        return 0 if math.isnan(b) else -1
    if math.isnan(b):
        return 1
    return -1 if a < b else (0 if a == b else 1)


def duration_secs(n: Number, checked: bool = True) -> float | None:
    u = unit_of(n.unit)
    if u is not None and u.name in _DUR:
        return n.val * _DUR[u.name]
    if checked:
        raise UnitErr(f"Not duration unit: {to_str(n)}")
    return None


def is_duration(n: Number) -> bool:
    return duration_secs(n, False) is not None


def n_compare(a: Number, b: Number) -> int:
    if a.unit != b.unit and a.unit is not None and b.unit is not None:
        if is_duration(a) and is_duration(b):
            x, y = _dur_ns(a), _dur_ns(b)
            return -1 if x < y else (0 if x == y else 1)
        raise UnitErr(f"{a.unit} <=> {b.unit}")
    return fcmp(a.val, b.val)


def _dur_ns(n: Number) -> int:
    return int(duration_secs(n) * 1e9)  # Fantom Duration((float * mult.ticks).toInt)


def n_equals(a: Number, b) -> bool:
    """haystack::Number.equals: same value (NaN == NaN) and same unit."""
    return isinstance(b, Number) and fcmp(a.val, b.val) == 0 and a.unit == b.unit


def n_is_int(n: Number) -> bool:
    f = n.val
    return not math.isnan(f) and not math.isinf(f) and f == math.floor(f) and -1e12 <= f <= 1e12


# --- equality and ordering (Fantom equals / compare) ----------------------------------------


def equals(a, b) -> bool:
    """Fantom `a == b` (Obj.equals): Number by value+unit, List by elements,
    Dict and Grid by identity."""
    if a is None or b is None:
        return a is b
    check_refused(a)
    check_refused(b)
    if isinstance(a, Number):
        return n_equals(a, b)
    if isinstance(a, bool) or isinstance(b, bool):
        return type(a) is type(b) and a == b
    if isinstance(a, list):
        return isinstance(b, list) and len(a) == len(b) and all(equals(x, y) for x, y in zip(a, b))
    if isinstance(a, (Dict, Grid, Fn)):
        return _identity_eq(a, b)
    if isinstance(a, Ref):
        return isinstance(b, Ref) and a.id == b.id  # xeto Ref.equals: id only, not dis
    if isinstance(a, dt.date) and not isinstance(a, dt.datetime):
        return type(b) is dt.date and a == b
    if type(a) is not type(b) and not (isinstance(a, str) and isinstance(b, str)):
        return False
    return a == b


def _identity_eq(a, b) -> bool:
    """Fantom == on Dicts, Grids and functions is identity.  Haxall shares
    objects where Python makes new ones (a constant dict literal is one
    object however often it is evaluated; {} is a singleton; a lambda's
    value may be its AST node), so two equal-looking values that are not the
    same Python object are refused rather than called different."""
    if a is b:
        return True
    if type(a) is not type(b) and not (isinstance(a, Dict) and isinstance(b, Dict)):
        return False
    if isinstance(a, Fn):
        if a.native and b.native:
            return False
        raise Unsupported("== of two functions (Haxall compares identity)")
    if not same(a, b):
        return False
    raise Unsupported(f"== of two equal {type_name(a)}s (Haxall compares identity, and may share the object)")


def compare(a, b) -> int:
    """Fantom `a <=> b` for two values of the same kind (null sorts first)."""
    if a is None:
        return 0 if b is None else -1
    if b is None:
        return 1
    check_refused(a)
    check_refused(b)
    if type_name(a) != type_name(b):
        raise Unsupported(f"Fantom compare of {type_name(a)} with {type_name(b)}")
    if isinstance(a, Number):
        return n_compare(a, b)
    if isinstance(a, DateTime):
        x, y = a.utc(), b.utc()
        return -1 if x < y else (0 if x == y else 1)
    if isinstance(a, Time):
        x, y = (a.hour, a.minute, a.second, a.nanos), (b.hour, b.minute, b.second, b.nanos)
    elif isinstance(a, (Ref, Uri, Symbol)) and type(a) is type(b):
        # no compare override: Fantom's Obj.compare compares toStr
        x, y = to_str(a).encode("utf-16-be"), to_str(b).encode("utf-16-be")
    elif isinstance(a, str):
        x, y = a.encode("utf-16-be"), b.encode("utf-16-be")  # Java compares UTF-16 code units
    elif isinstance(a, (bool, dt.date)):
        x, y = a, b
    elif a is b and isinstance(a, _Singleton):
        return 0
    else:
        raise Unsupported(f"comparing {type_name(a)} values")
    return -1 if x < y else (0 if x == y else 1)


# --- strings (Fantom toStr) ------------------------------------------------------------------------


def java_double(x: float) -> str:
    """Java's Double.toString (what Fantom Float.toStr uses)."""
    if math.isnan(x):
        return "NaN"
    if math.isinf(x):
        return "INF" if x > 0 else "-INF"
    if x == 0.0:
        return "-0.0" if math.copysign(1.0, x) < 0 else "0.0"
    r = repr(abs(x))
    sign = "-" if x < 0 else ""
    # shortest digits and decimal exponent from Python's repr
    if "e" in r:
        mant, exp = r.split("e")
        exp = int(exp)
    else:
        mant, exp = r, 0
    if "." in mant:
        ip, fp = mant.split(".")
    else:
        ip, fp = mant, ""
    digits = (ip + fp).lstrip("0")
    lead_zeros = len(ip + fp) - len((ip + fp).lstrip("0"))
    point = len(ip) + exp - lead_zeros  # decimal point position relative to digits
    digits = digits.rstrip("0") or "0"
    if len(digits) == 1:
        # Java renders at least two digits and then picks, among the 2-digit
        # decimals that round to x, the closest to x (Double.toString since
        # JDK 19): 4.9E-324, where the shortest decimal is 5e-324
        from decimal import ROUND_HALF_EVEN, Decimal

        exact = Decimal(abs(x))
        best = None
        for lead in (point - 1, point - 2):  # decimal exponent of the leading digit
            unit = Decimal(1).scaleb(lead - 1)
            k = int((exact / unit).to_integral_value(rounding=ROUND_HALF_EVEN))
            if 10 <= k <= 99 and float(Decimal(k) * unit) == abs(x):
                d = abs(Decimal(k) * unit - exact)
                if best is None or d < best[0]:
                    best = (d, k, lead)
        if best is not None:
            digits = str(best[1]).rstrip("0")
            point = best[2] + 1
    a = abs(x)
    if 1e-3 <= a < 1e7:
        if point <= 0:
            s = "0." + "0" * (-point) + digits
        elif point >= len(digits):
            s = digits + "0" * (point - len(digits)) + ".0"
        else:
            s = digits[:point] + "." + digits[point:]
        return sign + s
    e = point - 1
    frac = digits[1:] or "0"
    return f"{sign}{digits[0]}.{frac}E{e}"


def num_to_str(n: Number) -> str:
    f = n.val
    s = str(int(f)) if n_is_int(n) else java_double(f)
    if n.unit is not None and not (math.isnan(f) or math.isinf(f)):
        s += n.unit
    return s


def dict_to_str(d: Dict) -> str:
    """Etc.dictToStr (Dict.toStr): {name:val, marker, ref:@id}."""
    parts = []
    for n, v in d.items():
        if v is MARKER:
            parts.append(n)
        else:
            parts.append(f"{n}:{'@' if isinstance(v, Ref) else ''}{to_str(v)}")
    return "{" + ", ".join(parts) + "}"


def to_str(v) -> str:
    """Fantom `v.toStr` as Axon string concatenation uses it."""
    check_refused(v)
    if v is None:
        return "null"
    if isinstance(v, bool):
        return "true" if v else "false"
    if isinstance(v, str):
        return v
    if isinstance(v, Number):
        return num_to_str(v)
    if isinstance(v, DateTime):
        return v.to_str()
    if isinstance(v, dt.date):
        return _date_str(v)
    if isinstance(v, Time):
        return v.zinc()
    if isinstance(v, Ref):
        return v.id
    if isinstance(v, Symbol):
        return v.name
    if isinstance(v, Uri):
        return v.val
    if v is MARKER:
        return "✓"
    if v is NA:
        return "NA"
    if v is REMOVE:
        return "∅"
    if isinstance(v, list):
        return "[" + ", ".join(to_str(x) for x in v) + "]"
    if isinstance(v, DateSpan):
        return f"{_date_str(v.start)},{v.kind if v.kind == 'month' else _date_str(v.end)}"
    if isinstance(v, (Range, Span)):
        return v.to_str()
    if isinstance(v, Dict):
        return dict_to_str(v)
    if hasattr(v, "axon_str"):
        return v.axon_str()
    raise Unsupported(f"toStr of {type_name(v)}")


# --- zinc (as Haxall's ZincWriter writes values) -------------------------------------------------------


def _zinc_str(s: str) -> str:
    out = ['"']
    for c in s:
        o = ord(c)
        if c == '"':
            out.append('\\"')
        elif c == "\\":
            out.append("\\\\")
        elif c == "\n":
            out.append("\\n")
        elif c == "\r":
            out.append("\\r")
        elif c == "\t":
            out.append("\\t")
        elif c == "$":
            out.append("\\$")
        elif o < 0x20:
            out.append(f"\\u{{{o:x}}}")
        else:
            out.append(c)
    out.append('"')
    return "".join(out)


def to_zinc(v, nested: bool = False) -> str:
    """ZincWriter's value encoding; a grid inside another value (`nested`)
    is written between << and >> (writeNestedGrid)."""
    check_refused(v)
    if v is None:
        return "N"
    if v is True:
        return "T"
    if v is False:
        return "F"
    if isinstance(v, str):
        return _zinc_str(v)
    if isinstance(v, Number):
        f = v.val
        if math.isnan(f):
            return "NaN"
        if math.isinf(f):
            return "INF" if f > 0 else "-INF"
        return num_to_str(v)
    if isinstance(v, DateTime):
        # haystack DateTimeKind.valToStr: toIso for UTC, else toStr
        return v.to_str()[: -len(" UTC")] if v.tz == "UTC" else v.to_str()
    if isinstance(v, dt.date):
        return _date_str(v)
    if isinstance(v, Time):
        return v.zinc()
    if isinstance(v, Ref):
        return "@" + v.id + ("" if v.dis is None else " " + _zinc_str(v.dis))
    if isinstance(v, Uri):
        return v.zinc()
    if isinstance(v, Symbol):
        return "^" + v.name
    if v is MARKER:
        return "M"
    if v is NA:
        return "NA"
    if v is REMOVE:
        return "R"
    if isinstance(v, list):
        return "[" + ",".join(to_zinc(x, True) for x in v) + "]"
    if isinstance(v, Dict):
        parts = [k if x is MARKER else f"{k}:{to_zinc(x, True)}" for k, x in v.items()]
        return "{" + " ".join(parts) + "}"
    if isinstance(v, Grid):
        return "<<\n" + grid_zinc(v) + "\n>>" if nested else grid_zinc(v)
    if isinstance(v, DateSpan):
        return v.zinc()
    if isinstance(v, Range):
        return "ObjRange(" + _zinc_str(v.to_str()) + ")"
    if isinstance(v, Span):
        return "Span(" + _zinc_str(v.to_str()) + ")"
    if hasattr(v, "axon_zinc"):
        return v.axon_zinc()
    raise Unsupported(f"zinc of {type_name(v)}")


def grid_zinc(g: Grid) -> str:
    def meta(d: Dict) -> str:
        return "".join(" " + (k if x is MARKER else f"{k}:{to_zinc(x, True)}") for k, x in d.items())

    lines = ['ver:"3.0"' + meta(g.meta)]
    if not g.cols:
        lines.append("noCols")  # ZincWriter.writeGrid
    else:
        lines.append(",".join(c.name + meta(c.meta) for c in g.cols))
    for r in g.rows:
        if len(g.cols) == 1 and r.get(g.cols[0].name) is None:
            lines.append("N")  # ZincWriter.writeRow: an explicit N when it is the only column
            continue
        lines.append(",".join("" if r.get(c.name) is None else to_zinc(r.get(c.name), True) for c in g.cols))
    return "\n".join(lines) + "\n"


# --- operators ------------------------------------------------------------------------------------


def truth(v) -> bool:
    """A condition (if, and, or, not): Haxall casts it to Bool."""
    if v is True or v is False:
        return v
    if v is None:
        raise NullErr("null used as a condition")
    raise CastErr(f"{type_name(v)} cannot be cast to Bool")


def cond(v) -> bool:
    """An operand of `and`, `or` or `not`: these are operators, and Haxall
    wraps the cast's error in an EvalErr (an `if` condition's is not)."""
    try:
        return truth(v)
    except AxonErr as e:
        raise EvalErr(f"{e.fantom}: {e.msg}") from e


def not_(v) -> bool:
    return not cond(v)


def _binary_math(name, a, b, f):
    """Haxall's BinaryMath: Str coercion, null and NA propagation, then the
    type's own operation; errors from the operation become EvalErr."""
    if type_name(a) != type_name(b):
        if isinstance(a, str) or (isinstance(b, str) and not isinstance(a, Uri)):
            if name != "add":
                raise EvalErr(f"Unsupported {name} on Str")
            return to_str(a) + to_str(b)
    if a is None or b is None:
        return None
    if a is NA or b is NA:
        return NA
    check_refused(a)
    check_refused(b)
    try:
        return f(a, b)
    except EvalErr:
        raise
    except AxonErr as e:
        raise EvalErr(f"{e.fantom}: {e.msg}") from e


def _dur(b):
    if isinstance(b, Number):
        return duration_secs(b)
    return None


def _date_plus(d: dt.date, secs: float) -> dt.date:
    ns = round(secs * 1e9)
    day = 86400 * 10**9
    if ns % day != 0:
        raise ArgErr("Duration must be even num of days")
    return d + dt.timedelta(days=ns // day)


def _time_plus(t: Time, secs: float) -> Time:
    ns = (t.hour * 3600 + t.minute * 60 + t.second) * 10**9 + t.nanos + round(secs * 1e9)
    ns %= 86400 * 10**9
    s, nano = divmod(ns, 10**9)
    return Time(s // 3600, s % 3600 // 60, s % 60, nano)


def _span_plus(s: DateSpan, secs: float) -> DateSpan:
    """haystack DateSpan.plus/minus: DateSpan.make(start+d, end+d), a plain
    range whatever the original period."""
    return DateSpan(_date_plus(s.start, secs), _date_plus(s.end, secs))


def _dt_plus(d: DateTime, secs: float) -> DateTime:
    return DateTime(d.utc() + dt.timedelta(microseconds=round(secs * 1e6)), d.tz)


def _add(a, b):
    if isinstance(a, Number):
        if not isinstance(b, Number):
            raise CastErr(f"{type_name(b)} cannot be cast to Number")
        return n_plus(a, b)
    if isinstance(a, str):
        return a + b
    if isinstance(a, DateTime):
        if isinstance(b, Number):
            return _dt_plus(a, duration_secs(b))
        raise EvalErr(f"Unsupported operation: DateTime + {type_name(b)}")
    if isinstance(a, dt.date):
        if isinstance(b, Number):
            return _date_plus(a, duration_secs(b))
        raise EvalErr(f"Unsupported operation: Date + {type_name(b)}")
    if isinstance(a, Time):
        if isinstance(b, Number):
            return _time_plus(a, duration_secs(b))
        raise EvalErr(f"Unsupported operation: Time + {type_name(b)}")
    if isinstance(a, Uri):
        from baler.axon.lib import uri as _uri

        return _uri.add(a, b)
    if isinstance(a, DateSpan):
        if isinstance(b, Number):
            return _span_plus(a, duration_secs(b))
        raise EvalErr(f"Unsupported operation: DateSpan + {type_name(b)}")
    raise EvalErr(f"Unsupported operation {type_name(a)} add {type_name(b)}")


def _sub(a, b):
    if isinstance(a, Number):
        if not isinstance(b, Number):
            raise CastErr(f"{type_name(b)} cannot be cast to Number")
        return n_minus(a, b)
    if isinstance(a, DateTime):
        if isinstance(b, Number):
            return _dt_plus(a, -duration_secs(b))
        if isinstance(b, DateTime):
            secs = (a.utc() - b.utc()).total_seconds()
            return Number(secs / 3600.0, "hr")
        raise EvalErr(f"Unsupported operation: DateTime - {type_name(b)}")
    if isinstance(a, dt.date):
        if isinstance(b, Number):
            return _date_plus(a, -duration_secs(b))
        if type(b) is dt.date:
            return Number(float((a - b).days), "day")
        raise EvalErr(f"Unsupported operation: Date - {type_name(b)}")
    if isinstance(a, Time):
        if isinstance(b, Number):
            return _time_plus(a, -duration_secs(b))
        raise EvalErr(f"Unsupported operation: Time - {type_name(b)}")
    if isinstance(a, DateSpan):
        if isinstance(b, Number):
            return _span_plus(a, -duration_secs(b))
        raise EvalErr(f"Unsupported operation: DateSpan - {type_name(b)}")
    raise EvalErr(f"Unsupported operation {type_name(a)} sub {type_name(b)}")


def _mul(a, b):
    if isinstance(a, Number):
        if not isinstance(b, Number):
            raise CastErr(f"{type_name(b)} cannot be cast to Number")
        return n_mult(a, b)
    raise EvalErr(f"Unsupported mul on {type_name(a)}")


def _div(a, b):
    if isinstance(a, Number):
        if not isinstance(b, Number):
            raise CastErr(f"{type_name(b)} cannot be cast to Number")
        return n_div(a, b)
    raise EvalErr(f"Unsupported div on {type_name(a)}")


def add(a, b):
    return _binary_math("add", a, b, _add)


def sub(a, b):
    return _binary_math("sub", a, b, _sub)


def mul(a, b):
    return _binary_math("mul", a, b, _mul)


def div(a, b):
    return _binary_math("div", a, b, _div)


def neg(a):
    if a is None:
        return None
    if isinstance(a, Number):
        return Number(-a.val, a.unit)
    if a is NA:
        return NA
    raise EvalErr(f"Unsupported operation neg on {type_name(a)}")


def eq(a, b) -> bool:
    """The == operator: two Numbers are equal when their values are and their
    units match or either has none."""
    if isinstance(a, Number) and isinstance(b, Number):
        if fcmp(a.val, b.val) != 0:
            return False
        return a.unit == b.unit or a.unit is None or b.unit is None
    return equals(a, b)


def ne(a, b) -> bool:
    return not eq(a, b)


_COLLECTIONS = ("Dict", "List", "Grid")


def _cmp(a, b, opname) -> int:
    if a is None or b is None:
        return compare(a, b)
    ak, bk = kind(a), kind(b)
    if ak is not None and ak == bk and ak not in _COLLECTIONS:
        try:
            return compare(a, b)
        except EvalErr:
            raise
        except AxonErr as e:
            raise EvalErr(f"{e.fantom}: {e.msg}") from e
    raise EvalErr(f"Cannot compare types: {ak or type_name(a)} {opname} {bk or type_name(b)}")


def lt(a, b) -> bool:
    return _cmp(a, b, "<") < 0


def le(a, b) -> bool:
    return _cmp(a, b, "<=") <= 0


def gt(a, b) -> bool:
    return _cmp(a, b, ">") > 0


def ge(a, b) -> bool:
    return _cmp(a, b, ">=") >= 0


def cmp(a, b) -> Number:
    r = _cmp(a, b, "<=>")
    return Number(float((r > 0) - (r < 0)))


class _Default:
    """A missing argument whose parameter default is evaluated at the call."""

    def __repr__(self):
        return "DEFAULT"


DEFAULT = _Default()


class Span:
    """haystack::Span: [start, end) between two DateTimes of one time zone
    (only absolute spans: a relative span would read the clock)."""

    __slots__ = ("end", "start")

    def __init__(self, start: DateTime, end: DateTime):
        if start.tz != end.tz:
            raise ArgErr(f"Mismatched tz: {start.tz} != {end.tz}")
        if end < start:
            raise ArgErr("start > end")
        self.start, self.end = start, end

    @property
    def tz(self) -> str:
        return self.start.tz

    @staticmethod
    def of_dates(start: dt.date, end_excl: dt.date, tz: str) -> Span:
        return Span(midnight(start, tz), midnight(end_excl, tz))

    def aligns_to_dates(self) -> bool:
        return self.start.time() == Time(0, 0) and self.end.time() == Time(0, 0)

    def contains(self, ts: DateTime) -> bool:
        return self.start.utc() <= ts.utc() < self.end.utc()

    def __eq__(self, o):
        return isinstance(o, Span) and self.start == o.start and self.end == o.end

    __hash__ = None

    def to_str(self) -> str:
        if self.aligns_to_dates() and self.start != self.end:
            if self.end.date() - self.start.date() == dt.timedelta(days=1):
                return _date_str(self.start.date())
            return f"{_date_str(self.start.date())},{_date_str(self.end.date())}"
        return f"{self.start.to_str()},{self.end.to_str()}"


def midnight(d: dt.date, tz: str) -> DateTime:
    """Fantom Date.midnight(tz)."""
    local = dt.datetime(d.year, d.month, d.day, tzinfo=tz_info(tz))
    if _nonexistent(local):
        raise Unsupported(f"midnight of {d} does not exist in {tz} (DST)")
    return DateTime(local, tz_name(tz))


def _nonexistent(local: dt.datetime) -> bool:
    return local.astimezone(dt.timezone.utc).astimezone(local.tzinfo).replace(tzinfo=None) != \
        local.replace(tzinfo=None)


def make_datetime(d: dt.date, t: Time, tz: str) -> DateTime:
    """Fantom Date.toDateTime(time, tz) for a wall time that exists exactly
    once in the zone (a time in a DST gap or overlap is refused)."""
    info = tz_info(tz)
    local = dt.datetime(d.year, d.month, d.day, t.hour, t.minute, t.second, t.nanos // 1000, tzinfo=info)
    if t.nanos % 1000:
        raise Unsupported("a DateTime with nanoseconds")
    if _nonexistent(local) or local.utcoffset() != local.replace(fold=1).utcoffset():
        raise Unsupported(f"{d} {t.zinc()} is in a DST transition in {tz}")
    return DateTime(local, tz_name(tz))


# --- range, throw, catch --------------------------------------------------------------------------


class Range:
    """`a..b`: an inclusive range (Fantom Range for Numbers, haystack
    ObjRange otherwise)."""

    __slots__ = ("end", "start")

    def __init__(self, start, end):
        self.start, self.end = start, end

    def __repr__(self):
        return f"Range({self.start!r}, {self.end!r})"

    def __eq__(self, o):
        return isinstance(o, Range) and equals(self.start, o.start) and equals(self.end, o.end)

    __hash__ = None

    def to_str(self) -> str:
        return f"{to_str(self.start)}..{to_str(self.end)}"

    def contains(self, v) -> bool:
        """ObjRange.contains: start <= val && val <= end (Fantom compare)."""
        return compare(self.start, v) <= 0 and compare(v, self.end) <= 0


def range_(a, b):
    """RangeExpr.eval: two Dates make a DateSpan, anything else an ObjRange."""
    if type(a) is dt.date and type(b) is dt.date:
        return DateSpan(a, b)
    return Range(a, b)


def throw(v) -> ThrowErr:
    """The exception `throw v` raises (Haxall's Throw.eval)."""
    check_refused(v)
    if isinstance(v, Dict):
        if v.get("err") is MARKER and isinstance(v.get("dis"), str):
            return ThrowErr(v)
        tags = JMap.of(v)  # Throw.eval: a Str:Obj[:] HashMap
        if tags.m.get("dis") is None:
            tags.put("dis", "null")
    else:
        tags = JMap()
    tags.put("err", MARKER)
    if tags.m.get("dis") is None:
        tags.put("dis", "null" if v is None else to_str(v))
    return ThrowErr(tags.to_dict())


class TryReturn(Exception):
    """A `return` inside a try body: Haxall's ReturnErr, which TryCatch.eval
    catches, making the returned value the try expression's value.  Not an
    AxonErr: a catch never sees it."""

    def __init__(self, val):
        super().__init__()
        self.val = val


def caught(e: AxonErr) -> Dict:
    """The dict a `catch (e)` variable holds.  Haxall's error trace text, and
    the message and type of an error Haxall raises itself, are not
    reproduced: reading them raises Unsupported."""
    trace = Refused("Haxall's errTrace text is not reproduced")
    if isinstance(e, ThrowErr):
        return e.meta.set("errTrace", trace)
    jm = JMap()  # TryCatch.eval: a Fantom map literal (a HashMap) through Etc.makeDict
    jm.put("err", MARKER)
    jm.put("dis", Refused("Haxall's error message text is not reproduced"))
    jm.put("type", Refused("which Fantom error type Haxall raises here is not reproduced"))
    jm.put("errTrace", trace)
    return jm.to_dict()


# --- index and trap ----------------------------------------------------------------------------------


def trap(target, name: str):
    """`x->name`: a Dict's tag (an error if missing)."""
    check_refused(target)
    if isinstance(target, Dict):
        v = target.get(name)
        if v is None:
            raise UnknownNameErr(name)
        return check_refused(v)
    if target is None:
        raise NullErr(f"trap on null: {name}")
    raise Unsupported(f"-> on {type_name(target)}")


# --- literal constructors (used by generated code) ---------------------------------------------------


def date(y: int, m: int, d: int) -> dt.date:
    return dt.date(y, m, d)


def time(h: int, m: int, s: int = 0, ns: int = 0) -> Time:
    return Time(h, m, s, ns)


def ref(id_: str, dis: str | None = None) -> Ref:
    return Ref(id_, dis)


def uri(s: str) -> Uri:
    return Uri(s)


def symbol(s: str) -> Symbol:
    return Symbol(s)


def month(y: int, m: int) -> DateSpan:
    return DateSpan.month(y, m)


def dict_(m: dict) -> Dict:
    for v in m.values():
        check_refused(v)
    return Dict(m)


def partial(f, args: list) -> Fn:
    """`f(_, x)`: Haxall's PartialCall binds f and the given arguments now and
    returns a function of the holes."""
    holes = sum(1 for a in args if a is None)
    if not isinstance(f, Fn):
        raise EvalErr(f"Not a function: {type_name(f)}")

    def bound(*vals):
        it = iter(vals)
        return f(*[next(it) if a is None else a for a in args])

    fn = Fn(bound, f.name)
    fn.arity = fn.required = holes
    return fn


def return_in_operand(val) -> EvalErr:
    """A `return` inside an operator's operand: Haxall's UnaryOp/BinaryOp.eval
    catches the ReturnErr like any Err and raises EvalErr(e.toStr)."""
    return EvalErr("axon::ReturnErr")
