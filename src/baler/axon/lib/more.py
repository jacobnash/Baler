"""Axon functions for units, dates and times, parsing, regular expressions,
uris and math.

A port of Haxall 4.0.6's src/core/axon/fan/lib/AxonFuncs.fan and
src/ext/hxMath/fan/MathFuncs.fan, with the Fantom 1.0.83 sys behaviour they
call (FanInt/FanFloat/FanBool fromStr, Date/DateTime fields).  Copyright (c)
SkyFoundry LLC, Brian Frank and Andy Frank; Academic Free License 3.0 (see
../HAXALL_LICENSE).

NEVER WRONG: locale-dependent behaviour (Locale.cur, the locale's start of
week, toLocale formats), Java regex features outside a small common subset,
and inputs whose parse differs between Java and Python raise rt.Unsupported.
"""

from __future__ import annotations

import datetime as dt
import math
import re

from baler.axon import rt
from baler.axon import units as U
from baler.axon.lib import axfn
from baler.axon.lib.core import arg_err, bmp, need, num, to_int
from baler.axon.rt import (
    ArgErr,
    CastErr,
    DateTime,
    Dict,
    Number,
    ParseErr,
    Unsupported,
    type_name,
)
from baler.axon.tokenizer import KEYWORDS, load_unit
from baler.axon.values import Symbol, Time

# --- units ---------------------------------------------------------------------------------


def unit_sym(u: str) -> str:
    """The symbol Fantom prints for a unit id (its last id)."""
    x = U.find(u)
    return x.symbol if x is not None else u


def _load_unit(s: str):
    """Number.loadUnit(str) (unchecked): a symbol, or None if unknown."""
    sym = load_unit(s)
    return None if sym is None else unit_sym(sym)


@axfn()
def isMetric(val=None):
    if isinstance(val, Number) and val.unit is not None:
        m = _unit_metric(val.unit)
        if m is not None:
            return m
    if isinstance(val, Dict):
        country = val.get("geoCountry")
        if country is not None:
            return not rt.equals(country, "US")
        unit = val.get("unit")
        if unit is not None:
            sym = load_unit(need(unit, str, "Str"))
            if sym is None:
                raise ParseErr(f"Unit not found: {unit}")
            m = _unit_metric(sym)
            if m is not None:
                return m
    # Locale.cur.country != "US"
    return rt.locale("isMetric of a value without a unit or country") != "en-US"


def _unit_metric(sym: str):
    s = unit_sym(sym)
    if s in ("°F", "Δ°F"):
        return False
    if s in ("°C", "Δ°C"):
        return True
    return None


@axfn()
def unit(val):
    if val is None:
        return None
    return need(val, Number, "Number").unit


@axfn()
def unitsEq(a, b):
    if a is None or b is None:
        return False
    return need(a, Number, "Number").unit == need(b, Number, "Number").unit


def _target_unit(u):
    if isinstance(u, Number):
        return u.unit
    return _load_unit(need(u, str, "Str"))


@axfn()
def to(val, unit):
    if val is None:
        return None
    v = need(val, Number, "Number")
    if unit is None:
        return Number(v.val)
    u = _target_unit(unit)
    if v.unit == u:
        return v
    if v.unit is None:
        return Number(v.val, u)
    if u is None:
        return Number(v.val)
    a, b = U.find(v.unit), U.find(u)
    if a.dim != b.dim:
        raise rt.Err(f"Incovertible units: {a.name} and {b.name}")
    return Number(U.convert(v.val, a, b), u)


@axfn("as")
def as_(val, unit):
    if val is None:
        return None
    v = need(val, Number, "Number")
    if unit is None:
        return v
    u = _target_unit(unit)
    if v.unit == u:
        return v
    return Number(v.val, u)


@axfn()
def parseUnit(val, checked=True):
    s = need(val, str, "Str")
    sym = load_unit(s)
    if sym is None or s.startswith("_") and U.db().by_id.get(s) is None:
        if rt.truth(checked):
            raise ParseErr(f"Unit not found: {s}")
        return None
    return unit_sym(sym)


# --- math (hxMath) ---------------------------------------------------------------------------


def _n(val) -> Number:
    return need(val, Number, "Number")


@axfn()
def floor(val):
    v = _n(val)
    return Number(float(math.floor(v.val)) if math.isfinite(v.val) else v.val, v.unit)


@axfn()
def ceil(val):
    v = _n(val)
    return Number(float(math.ceil(v.val)) if math.isfinite(v.val) else v.val, v.unit)


@axfn("round")
def round_(val):
    v = _n(val)
    return Number(_rint(v.val), v.unit)


def _rint(f: float) -> float:
    """Java Math.rint: nearest integer, ties to even."""
    if not math.isfinite(f):
        return f
    return float(round(f))


@axfn()
def sqrt(val):
    return Number(math.sqrt(v) if (v := _n(val).val) >= 0 else math.nan)


@axfn()
def remainder(a, b):
    x, y = _n(a), _n(b)
    return Number(_java_rem(x.val, y.val), x.unit)


def _java_rem(a: float, b: float) -> float:
    if b == 0 or math.isinf(a) or math.isnan(a) or math.isnan(b):
        return math.nan
    if math.isinf(b):
        return a
    return math.fmod(a, b)


@axfn()
def pi():
    return Number(math.pi)


# --- dates and times ---------------------------------------------------------------------------


def _date_of(v):
    if isinstance(v, DateTime):
        return v.date()
    if type(v) is dt.date:
        return v
    raise Unsupported(f"date field of {type_name(v)}")


def _time_of(v):
    if isinstance(v, DateTime):
        return v.time()
    if isinstance(v, Time):
        return v
    raise Unsupported(f"time field of {type_name(v)}")


@axfn()
def year(d):
    return Number(float(_date_of(d).year), "yr")


@axfn()
def month(d):
    return Number(float(_date_of(d).month), "mo")


@axfn()
def day(d):
    return Number(float(_date_of(d).day), "day")


@axfn()
def startOfWeek():
    """Weekday.localeStartOfWeek: Sunday (0) in en-US."""
    rt.locale("startOfWeek")
    return Number(0.0, "day")


@axfn()
def hour(t):
    return Number(float(_time_of(t).hour), "hr")


@axfn()
def minute(t):
    return Number(float(_time_of(t).minute), "min")


@axfn()
def second(t):
    return Number(float(_time_of(t).second), "sec")


def _weekday(t) -> int:
    return (_date_of(t).weekday() + 1) % 7  # Fantom Weekday: sun=0


@axfn()
def weekday(t):
    return Number(float(_weekday(t)), "day")


@axfn()
def isWeekend(t):
    return _weekday(t) in (0, 6)


@axfn()
def isWeekday(t):
    return _weekday(t) not in (0, 6)


@axfn()
def tz(dt_=None):
    if dt_ is None:
        return rt.DEFAULT_TZ
    return need(dt_, DateTime, "DateTime").tz


@axfn()
def dateTime(d, t, tz=None):
    d = need(d, dt.date, "Date")
    t = need(t, Time, "Time")
    return rt.make_datetime(d, t, rt.DEFAULT_TZ if tz is None else need(tz, str, "Str"))


@axfn()
def date(val, month=None, day=None):
    if isinstance(val, DateTime):
        return val.date()
    if isinstance(val, Number):
        y, m, d = to_int(val), to_int(month), to_int(day)
        if not 1 <= m <= 12:
            raise IndexErr(str(m - 1))
        try:
            return dt.date(y, m, d)
        except ValueError as e:
            raise ArgErr(str(e)) from e
    raise ArgErr(f"Invalid val type: {type_name(val)}")


@axfn()
def time(val, minutes=None, secs=Number(0.0)):
    if isinstance(val, DateTime):
        return val.time()
    if isinstance(val, Number):
        h, m, s = to_int(val), to_int(minutes), to_int(secs)
        if not (0 <= h < 24 and 0 <= m < 60 and 0 <= s < 60):
            raise ArgErr(f"Invalid time: {h}:{m}:{s}")
        return Time(h, m, s)
    raise ArgErr(f"Invalid val type: {type_name(val)}")


@axfn()
def toTimeZone(val, tz):
    name = rt.tz_name(need(tz, str, "Str"))
    if isinstance(val, DateTime):
        return DateTime(val.utc(), name)
    if isinstance(val, rt.Span):
        if val.tz == name:
            return val
        return rt.Span(DateTime(val.start.utc(), name), DateTime(val.end.utc(), name))
    raise ArgErr(f"Invalid val type: {type_name(val)}")


def _month_days(y: int, m: int) -> int:
    nxt = dt.date(y + (m == 12), m % 12 + 1, 1)
    return (nxt - dt.date(y, m, 1)).days


@axfn()
def numDaysInMonth(month=None):
    if type(month) is dt.date:
        d = month
    elif isinstance(month, Number):
        d = dt.date(today_date().year, to_int(month), 1)
    elif month is None:
        d = today_date()
    else:
        raise ArgErr(f"Invalid month arg: {rt.to_str(month)}")
    return Number(float(_month_days(d.year, d.month)), "day")


@axfn()
def isLeapYear(year):
    y = to_int(year)
    return y % 4 == 0 and (y % 100 != 0 or y % 400 == 0)


@axfn()
def dst(dt_):
    d = need(dt_, DateTime, "DateTime")
    return bool(d.dt.dst())


@axfn()
def hoursInDay(dt_):
    d = need(dt_, DateTime, "DateTime")
    day0 = d.date()
    a = rt.midnight(day0, d.tz)
    b = rt.midnight(day0 + dt.timedelta(days=1), d.tz)
    return Number((b.utc() - a.utc()).total_seconds() / 3600)


@axfn()
def dayOfYear(val):
    return Number(float(_date_of(val).timetuple().tm_yday), "day")


@axfn()
def weekOfYear(val, startOfWeek=None):
    if startOfWeek is None:
        rt.locale("weekOfYear's default start of week")
        sow = 0  # the "en" locale's weekdayStart is sun
    else:
        sow = to_int(startOfWeek)
    if not 0 <= sow <= 6:
        raise IndexErr(str(sow))
    d = _date_of(val)
    first_wd = (dt.date(d.year, 1, 1).weekday() + 1) % 7
    last_in_first = 7 - (first_wd - sow)
    if d.month == 1 and d.day <= last_in_first:
        return Number(1.0, "wk")
    doy = d.timetuple().tm_yday
    return Number(float((doy - last_in_first - 1) // 7 + 2), "wk")


@axfn()
def firstOfMonth(date):
    d = need(date, dt.date, "Date")
    return d.replace(day=1)


@axfn()
def lastOfMonth(date):
    d = need(date, dt.date, "Date")
    return d.replace(day=_month_days(d.year, d.month))


@axfn()
def toJavaMillis(dt_):
    d = need(dt_, DateTime, "DateTime")
    delta = d.utc() - dt.datetime(1970, 1, 1, tzinfo=dt.timezone.utc)
    ms = (delta.days * 86400 + delta.seconds) * 1000 + delta.microseconds // 1000
    return Number(float(ms), "ms")


@axfn()
def fromJavaMillis(millis, tz=None):
    ms = to_int(millis)
    name = rt.DEFAULT_TZ if tz is None else rt.tz_name(need(tz, str, "Str"))
    t = dt.datetime(1970, 1, 1, tzinfo=dt.timezone.utc) + dt.timedelta(milliseconds=ms)
    return DateTime(t, name)


@axfn()
def occurred(ts, range):
    from baler.axon.lib.data import to_date_span
    if isinstance(ts, DateTime):
        ts = ts.date()
    elif type(ts) is not dt.date:
        raise arg_err("occurred", ts)
    s = to_date_span(range)
    return s.start <= ts <= s.end


@axfn()
def numDays(span):
    from baler.axon.lib.data import to_span
    s = to_span(span)
    return Number(float((s.end.date() - s.start.date()).days), "day")


# the clock: Baler's runtime reads it in DEFAULT_TZ (the harness marks such cases)
def now_dt() -> DateTime:
    return DateTime(dt.datetime.now(dt.timezone.utc), rt.DEFAULT_TZ)


def today_date() -> dt.date:
    return now_dt().date()


@axfn()
def now():
    return now_dt()


@axfn()
def today():
    return today_date()


@axfn()
def yesterday():
    return today_date() - dt.timedelta(days=1)


def _span_dates(a: dt.date, b_excl: dt.date):
    return rt.DateSpan(a, b_excl - dt.timedelta(days=1))


@axfn()
def thisMonth():
    t = today_date()
    return rt.DateSpan.month(t.year, t.month)


@axfn()
def lastMonth():
    t = today_date().replace(day=1) - dt.timedelta(days=1)
    return rt.DateSpan.month(t.year, t.month)


@axfn()
def pastWeek():
    raise Unsupported("pastWeek (DateSpan period 'pastWeek')")


@axfn()
def pastMonth():
    raise Unsupported("pastMonth (DateSpan period 'pastMonth')")


# --- parsing -----------------------------------------------------------------------------------


def _checked(checked) -> bool:
    return rt.truth(checked)


@axfn()
def parseBool(val, checked=True):
    s = need(val, str, "Str")
    if s == "true":
        return True
    if s == "false":
        return False
    if not _checked(checked):
        return None
    raise ParseErr(f"Invalid Bool: '{s}'")


_RADIX_DIGITS = "0123456789abcdefghijklmnopqrstuvwxyz"


@axfn()
def parseInt(val, radix=Number(10.0), checked=True):
    s = need(val, str, "Str")
    r = to_int(radix)
    i = _parse_int(s, r)
    if i is None:
        if not _checked(checked):
            return None
        raise ParseErr(f"Invalid Int: '{s}'")
    return Number(float(i))


def _parse_int(s: str, r: int):
    if not s.isascii():
        raise Unsupported("parseInt of non-ASCII text (Java accepts other digits)")
    if r == 16:  # FanInt.parseHex: no sign, no overflow check
        v = 0
        for c in s:
            if c not in "0123456789abcdefABCDEF":
                return None
            v = ((v << 4) | int(c, 16)) & (2**64 - 1)
        return v - 2**64 if v >= 2**63 else v
    if not 2 <= r <= 36:
        raise Unsupported(f"parseInt radix {r}")
    if r != 10 and s[:1] == "-":
        return None
    m = re.fullmatch(r"[+-]?([0-9a-zA-Z]+)", s)
    if not m or any(_RADIX_DIGITS.find(c.lower()) >= r or _RADIX_DIGITS.find(c.lower()) < 0 for c in m.group(1)):
        return None
    v = int(s, r)
    if not -(2**63) <= v < 2**63:
        return None
    return v


_JAVA_FLOAT = re.compile(r"[+-]?(NaN|Infinity|(\d+\.?\d*|\.\d+)([eE][+-]?\d+)?[fFdD]?)")


@axfn()
def parseFloat(val, checked=True):
    s = need(val, str, "Str")
    if s in ("NaN", "INF", "-INF"):
        return Number({"NaN": math.nan, "INF": math.inf, "-INF": -math.inf}[s])
    t = _jtrim(s)
    if not t.isascii():
        raise Unsupported("parseFloat of non-ASCII text")
    if re.fullmatch(r"[+-]?0[xX].*", t):
        raise Unsupported("parseFloat of a Java hex float")
    if not _JAVA_FLOAT.fullmatch(t):
        if not _checked(checked):
            return None
        raise ParseErr(f"Invalid Float: '{s}'")
    t = t.rstrip("fFdD") if not t.endswith(("NaN", "Infinity")) else t
    return Number(float(t.replace("Infinity", "inf")))


def _jtrim(s: str) -> str:
    i, j = 0, len(s)
    while i < j and s[i] <= " ":
        i += 1
    while j > i and s[j - 1] <= " ":
        j -= 1
    return s[i:j]


_ZINC_NUM = re.compile(r"(-?\d+(?:\.\d+)?(?:[eE][+-]?\d+)?)([a-zA-Z%_/$\u0080-￿]*)")


@axfn()
def parseNumber(val, checked=True):
    s = need(val, str, "Str")
    ch = s[:1]
    if ch.isdigit() and not ch.isascii():
        raise Unsupported("parseNumber of a non-ASCII digit")
    if ch and (("0" <= ch <= "9") or ch in "-NI"):
        if s == "NaN":
            return Number(math.nan)
        if s == "INF":
            return Number(math.inf)
        if s == "-INF":
            return Number(-math.inf)
        m = _ZINC_NUM.fullmatch(s)
        if not m:
            raise Unsupported(f"parseNumber of {s!r} (ZincReader's reading not reproduced)")
        u = m.group(2) or None
        if u is not None:
            sym = load_unit(u)
            if sym is None:
                raise Unsupported(f"parseNumber with an unknown unit {u!r}")
            u = unit_sym(sym)
        return Number(float(m.group(1)), u)
    if not _checked(checked):
        return None
    raise ParseErr(f"Invalid number: {s}")


@axfn()
def isKeyword(val):
    return need(val, str, "Str") in KEYWORDS


# --- regex: a subset where Java and Python agree ------------------------------------------------

_RX_TOKEN = re.compile(r"""
    \\[dDwWsS.\\\-\[\](){}*+?^$|/:,=!<>@#%&'"~` ] | \\[tnrf] | \\[bB]
  | \[\^?(?:\\[dDwWs.\\\-\[\]^]|\\[tnr]|[^\\\[\]])+\]
  | \(\?: | [()|^$.]
  | [*+?](?:\?)? | \{\d+(?:,\d*)?\}\??
  | [A-Za-z0-9 _\-,:;=!<>@#%&'"~/`]
""", re.VERBOSE)


def _regex(rx) -> re.Pattern:
    s = need(rx, str, "Str")
    if not s.isascii():
        raise Unsupported("regex with non-ASCII text")
    pos = 0
    while pos < len(s):
        m = _RX_TOKEN.match(s, pos)
        if not m:
            raise Unsupported(f"regex construct at {s[pos:pos + 6]!r} (Java and Python may differ)")
        tok = m.group()
        if tok.startswith("[") and ("&&" in tok or "[" in tok[1:-1].replace("\\[", "")):
            raise Unsupported("regex class with nested classes or &&")
        pos = m.end()
    try:
        return re.compile(s, re.ASCII)
    except re.error as e:
        raise Unsupported(f"regex {s!r}: {e}") from e


def _subject(s) -> str:
    s = need(s, str, "Str")
    if not s.isascii() or any(c in s for c in "\r\n\x0b\x0c\x85"):
        raise Unsupported("regex on text with line terminators or non-ASCII characters")
    return s


@axfn()
def reMatches(regex, s):
    return _regex(regex).fullmatch(_subject(s)) is not None


@axfn()
def reFind(regex, s):
    m = _regex(regex).search(_subject(s))
    return m.group() if m else None


@axfn()
def reFindAll(regex, s):
    rx, text = _regex(regex), _subject(s)
    out, pos = [], 0
    while pos <= len(text):
        m = rx.search(text, pos)
        if not m:
            break
        out.append(m.group())
        pos = m.end() if m.end() > m.start() else m.end() + 1
    return out


@axfn()
def reGroups(regex, s):
    m = _regex(regex).search(_subject(s))
    if not m:
        return None
    return [m.group(0)] + [m.group(i) for i in range(1, (m.re.groups or 0) + 1)]


from baler.axon.rt import IndexErr

_ = (CastErr, Symbol, bmp, num)


# --- hxMath: functions of one float, bits, folds -------------------------------------------------

def _f1(name, f):
    def g(val):
        x = _n(val).val
        try:
            return Number(f(x))
        except (ValueError, OverflowError):
            raise Unsupported(f"{name}({x}) (Java returns NaN/INF where Python raises)") from None
    g.__name__ = name
    axfn(name)(g)


for _name, _f in (("exp", math.exp), ("logE", math.log), ("log10", math.log10), ("acos", math.acos),
                  ("asin", math.asin), ("atan", math.atan), ("cos", math.cos), ("cosh", math.cosh),
                  ("sin", math.sin), ("sinh", math.sinh), ("tan", math.tan), ("tanh", math.tanh),
                  ("toDegrees", math.degrees), ("toRadians", math.radians)):
    _f1(_name, _f)


@axfn()
def atan2(y, x):
    return Number(math.atan2(_n(y).val, _n(x).val))


@axfn("pow")
def pow_(val, exp):
    a, b = _n(val).val, _n(exp).val
    try:
        r = math.pow(a, b)
    except (ValueError, OverflowError):
        raise Unsupported(f"pow({a}, {b}) (Java returns NaN/INF where Python raises)") from None
    return Number(r)


def _int64(i: int) -> int:
    i &= 2**64 - 1
    return i - 2**64 if i >= 2**63 else i


def _bits(name, f, n=2):
    def g2(a, b):
        return Number(float(_int64(f(to_int(a), to_int(b)))))

    def g1(a):
        return Number(float(_int64(f(to_int(a)))))
    g = g2 if n == 2 else g1
    g.__name__ = name
    axfn(name)(g)


_bits("bitNot", lambda a: ~a, 1)
_bits("bitAnd", lambda a, b: a & b)
_bits("bitOr", lambda a, b: a | b)
_bits("bitXor", lambda a, b: a ^ b)
_bits("bitShiftl", lambda a, b: a << (b & 63))       # Java long shifts use the low 6 bits
_bits("bitShiftr", lambda a, b: (a & (2**64 - 1)) >> (b & 63))  # Fantom shiftr is unsigned (>>>)


class FoldMath:
    """hxMath FoldMath: collects the values; NA makes the result NA; the
    unit is the first value's (not checked)."""

    def __init__(self, kind):
        self.kind, self.vals, self.unit, self.mode = kind, [], None, "first"

    def add(self, v):
        if self.mode == "na":
            return
        if v is rt.NA:
            self.mode = "na"
            return
        num_ = need(v, Number, "Number")
        if not self.vals:
            self.unit = num_.unit
        self.vals.append(num_.val)
        self.mode = "ok"

    def finish(self):
        if self.mode == "first":
            return None
        if self.mode == "na":
            return rt.NA
        xs = self.vals
        if self.kind == "mean":
            r = _sum(xs) / len(xs)
        elif self.kind == "median":
            if any(math.isnan(x) for x in xs):
                raise Unsupported("median with NaN (Java's sort order)")
            ys = sorted(xs)
            k = len(ys)
            r = ys[k // 2] if k % 2 else (ys[k // 2 - 1] + ys[k // 2]) / 2
        elif self.kind == "standardDeviation":
            m = _sum(xs) / len(xs)
            sq = 0.0
            for x in xs:
                sq += (x - m) * (x - m)
            r = math.sqrt(sq / (len(xs) - 1)) if len(xs) > 1 else math.nan  # Java: 0.0/0 is NaN
        else:
            raise Unsupported(self.kind)
        return Number(r, self.unit)


def _sum(xs) -> float:
    s = 0.0
    for x in xs:  # left to right, as Java's loop (not fsum)
        s += x
    return s


def _mathfold(kind):
    from baler.axon.lib.core import FOLD_END, FOLD_START

    def f(val, acc):
        if val is FOLD_START:
            return FoldMath(kind)
        if acc is None:
            raise rt.NullErr("fold accumulator is null")
        if not isinstance(acc, FoldMath):
            raise CastErr(f"{type_name(acc)} cannot be cast to Fold")
        if val is FOLD_END:
            return acc.finish()
        if val is not None:
            acc.add(val)
        return acc
    f.__name__ = kind
    axfn(kind)(f)


for _k in ("median", "standardDeviation"):
    _mathfold(_k)


@axfn()
def mean(val, acc):
    """hxMath mean is avg."""
    from baler.axon.lib import FUNCS
    return FUNCS["avg"].f(val, acc)
