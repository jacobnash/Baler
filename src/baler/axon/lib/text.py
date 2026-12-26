"""Axon's format and parseDate/parseTime/parseDateTime: locale patterns.

A port of Fantom 1.0.83's sys DateTimeStr.java (Date/Time/DateTime
toLocale and fromLocale), FanNum.java (NumPattern, NumDigits), the
toLocale of FanInt/FanFloat/FanBool, and Haxall 4.0.6's
haystack NumberFormat.fan and AxonFuncs.fan format/parseDate/parseTime/
parseDateTime.  Copyright (c) Brian Frank and Andy Frank, SkyFoundry LLC;
Academic Free License 3.0 (see ../HAXALL_LICENSE).

The locale's strings (month and weekday names, default patterns, number
symbols, duration abbreviations) are Fantom's "en-US" locale
(src/sys/locale/en.props and en-US.props, src/core/haystack/locale/en.props;
Haxall's Java default locale in the haxall:side image); anything that reads
them goes through rt.locale(), which refuses when no locale is set or the
locale is not "en-US".

NEVER WRONG: inputs where the Java code would take a path not reproduced
here (exponent formatting, numbers too large for a long, fixed-offset
"GMT+n" zones, pattern errors raised from inside a catch) raise
rt.Unsupported.
"""

from __future__ import annotations

import datetime as dt
import math

from baler.axon import rt
from baler.axon import units as U
from baler.axon.lib import axfn
from baler.axon.lib.core import need
from baler.axon.rt import ArgErr, DateTime, Number, ParseErr, Unsupported, type_name
from baler.axon.values import MARKER, NA, Ref, Symbol, Time, Uri

# --- the "en" locale ------------------------------------------------------------------------------

_MON_ABBR = ["Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec"]
_MON_FULL = ["January", "February", "March", "April", "May", "June", "July", "August", "September", "October",
             "November", "December"]
# Fantom Weekday ordinals: sun=0 .. sat=6
_WD_ABBR = ["Sun", "Mon", "Tue", "Wed", "Thu", "Fri", "Sat"]
_WD_FULL = ["Sunday", "Monday", "Tuesday", "Wednesday", "Thursday", "Friday", "Saturday"]
# en-US: en.props with en-US.props's dateTime and time
_EN = {"dateTime": "D-MMM-YYYY WWW k:mm:ssAA zzz", "date": "D-MMM-YYYY", "time": "k:mmAA", "int": "#,###",
       "boolTrue": "True", "boolFalse": "False", "quarter": "Quarter", "minus": "-", "decimal": ".",
       "grouping": ",", "posInf": "∞", "negInf": "-∞", "nan": "�", "msAbbr": "ms",
       "secAbbr": "sec", "minAbbr": "min", "hourAbbr": "hr", "dayAbbr": "day"}
# haystack locale: unit name -> default Number pattern
_NUMBER_PATTERNS = {"byte": "B", "us_dollar": "U#,##0.00", "euro": "#,##0.00U", "pound_sterling": "U#,##0.00",
                    "japanese_yen": "#,##0", "south_korean_won": "#,##0"}


def _en(key: str, why: str) -> str:
    rt.locale(why)
    return _EN[key]


def _month_by_name(name: str):
    rt.locale("parsing a month name")
    for i in range(12):
        if name in (_MON_ABBR[i].lower(), _MON_FULL[i].lower()):
            return i + 1
    return None


# --- DateTimeStr: formatting ----------------------------------------------------------------------


class _Fields:
    def __init__(self, val):
        self.val = val
        self.year = self.mon = self.day = self.hour = self.min = self.sec = self.ns = 0
        self.mon = None
        self.weekday = None
        self.tz = None
        self.dst = False
        self.offset = 0
        self.abbr = None
        if isinstance(val, DateTime):
            d = val.dt
            self.year, self.mon, self.day = d.year, d.month, d.day
            self.hour, self.min, self.sec, self.ns = d.hour, d.minute, d.second, d.microsecond * 1000
            self.weekday = (d.weekday() + 1) % 7
            self.tz = val.tz
            self.dst = bool(d.dst())
            self.offset = int(d.utcoffset().total_seconds())
            self.abbr = d.tzname()
        elif isinstance(val, dt.date):
            self.year, self.mon, self.day = val.year, val.month, val.day
            self.weekday = (val.weekday() + 1) % 7
        elif isinstance(val, Time):
            self.hour, self.min, self.sec, self.ns = val.hour, val.minute, val.second, val.nanos


def _suffix(n: int) -> str:
    if n in (11, 12, 13):
        return "th"
    return {1: "st", 2: "nd", 3: "rd"}.get(n % 10, "th")


def _pad2(v: int, n: int) -> str:
    if n == 2:
        return f"{v:02d}"
    return str(v)


def dt_format(val, pattern: str) -> str:
    """DateTimeStr.format for a Date, Time or DateTime."""
    f = _Fields(val)
    out: list[str] = []
    n_pat = len(pattern)
    i = 0
    while i < n_pat:
        c = pattern[i]
        if c == "'":
            lit = 0
            while True:
                i += 1
                if i >= n_pat:
                    raise ArgErr("Invalid pattern: unterminated literal")
                c = pattern[i]
                if c == "'":
                    break
                out.append(c)
                lit += 1
            if lit == 0:
                out.append("'")
            i += 1
            continue
        n = 1
        while i + 1 < n_pat and pattern[i + 1] == c:
            i += 1
            n += 1
        bad = False
        if c == "Y":
            if n == 2:
                out.append(f"{f.year % 100:02d}")
            elif n == 4:
                out.append(str(f.year))
            else:
                bad = True
        elif c == "M":
            if f.mon is None:
                raise ArgErr("Month not available")
            if n == 4:
                rt.locale("a month name")
                out.append(_MON_FULL[f.mon - 1])
            elif n == 3:
                rt.locale("a month name")
                out.append(_MON_ABBR[f.mon - 1])
            elif n in (1, 2):
                out.append(_pad2(f.mon, n))
            else:
                bad = True
        elif c == "D":
            if n == 3:
                out.append(f"{f.day}{_suffix(f.day)}")
            elif n in (1, 2):
                out.append(_pad2(f.day, n))
            else:
                bad = True
        elif c == "W":
            if f.weekday is None:
                raise ArgErr("Weekday not available")
            if n == 4:
                rt.locale("a weekday name")
                out.append(_WD_FULL[f.weekday])
            elif n == 3:
                rt.locale("a weekday name")
                out.append(_WD_ABBR[f.weekday])
            else:
                bad = True
        elif c == "Q":
            if f.mon is None:
                raise Unsupported("a quarter of a value without a month (a NullErr in Fantom)")
            q = (f.mon - 1) // 3 + 1
            if n == 4:
                out.append(f"{q}{_suffix(q)} {_en('quarter', 'the quarter label')}")
            elif n == 3:
                out.append(f"{q}{_suffix(q)}")
            elif n == 1:
                out.append(str(q))
            else:
                bad = True
        elif c == "V":
            woy = _week_of_year(f.val)
            if woy < 1:
                raise ArgErr("Week of year not available")
            if n == 3:
                out.append(f"{woy}{_suffix(woy)}")
            elif n in (1, 2):
                out.append(_pad2(woy, n))
            else:
                bad = True
        elif c in "hk":
            h = f.hour
            if c == "k":
                if h == 0:
                    h = 12
                elif h > 12:
                    h -= 12
            if n in (1, 2):
                out.append(_pad2(h, n))
            else:
                bad = True
        elif c == "m":
            if n in (1, 2):
                out.append(_pad2(f.min, n))
            else:
                bad = True
        elif c == "s":
            if n in (1, 2):
                out.append(_pad2(f.sec, n))
            else:
                bad = True
        elif c == "S":
            if f.sec != 0 or f.ns != 0:
                if n in (1, 2):
                    out.append(_pad2(f.sec, n))
                else:
                    bad = True
        elif c in "aA":
            if n == 1:
                s = "a" if f.hour < 12 else "p"
            elif n == 2:
                s = "am" if f.hour < 12 else "pm"
            else:
                bad = True
                s = ""
            out.append(s.upper() if c == "A" else s)
        elif c in "fF":
            req = opt = 0
            if c == "F":
                opt = n
            else:
                req = n
                while i + 1 < n_pat and pattern[i + 1] == "F":
                    i += 1
                    opt += 1
            frac, tenth = f.ns, 100000000
            for _ in range(9):
                if req > 0:
                    req -= 1
                else:
                    if frac == 0 or opt <= 0:
                        break
                    opt -= 1
                out.append(str(frac // tenth))
                frac %= tenth
                tenth //= 10
        elif c == "z":
            if f.tz is None:
                raise Unsupported("a time zone in a pattern for a value without one (an IllegalStateException)")
            if n == 1:
                off = f.offset
                if off == 0:
                    out.append("Z")
                else:
                    sign = "-" if off < 0 else "+"
                    off = abs(off)
                    out.append(f"{sign}{off // 3600:02d}:{off % 3600 // 60:02d}")
            elif n == 3:
                if not (f.abbr and f.abbr.isalpha()):
                    raise Unsupported(f"the abbreviation of time zone {f.tz}")
                out.append(f.abbr)
            elif n == 4:
                out.append(f.tz)
            else:
                bad = True
        else:
            if c.isascii() and c.isalpha():
                raise ArgErr(f"Invalid pattern: unsupported char '{c}'")
            if i + 1 < n_pat:
                nxt = pattern[i + 1]
                if nxt == "F" and f.ns == 0:
                    i += 1
                    continue
                if nxt == "S" and f.sec == 0 and f.ns == 0:
                    i += 1
                    continue
            out.append(c)
        if bad:
            raise ArgErr(f"Invalid pattern: unsupported num of '{c}' (x{n})")
        i += 1
    return "".join(out)


def _week_of_year(val) -> int:
    from baler.axon.lib.more import weekOfYear

    if isinstance(val, (DateTime, dt.date)):
        return int(weekOfYear(val).val)
    return 0


# --- DateTimeStr: parsing -------------------------------------------------------------------------


class _Bad(Exception):
    pass


class _Parser:
    def __init__(self, pattern: str, s: str):
        self.pattern = pattern
        self.s = s
        self.pos = 0
        self.year = self.day = self.hour = self.min = self.sec = self.ns = 0
        self.mon = None
        self.tz_name = None
        self.tz_offset = None

    def ch(self) -> str:
        if self.pos >= len(self.s):
            raise _Bad("end of string")
        c = self.s[self.pos]
        self.pos += 1
        return c

    def req_digit(self) -> int:
        c = self.ch()
        if "0" <= c <= "9":
            return ord(c) - 48
        raise _Bad(f"Expected digit, not {c!r}")

    def opt_digit(self) -> int:
        if self.pos < len(self.s) and "0" <= self.s[self.pos] <= "9":
            self.pos += 1
            return ord(self.s[self.pos - 1]) - 48
        return -1

    def parse_int(self, n: int) -> int:
        v = 0
        for _ in range(n):
            v = v * 10 + self.req_digit()
        if n == 1:
            d = self.opt_digit()
            if d >= 0:
                v = v * 10 + d
        return v

    def parse_mon(self) -> int:
        out = []
        while self.pos < len(self.s):
            c = self.s[self.pos]
            if "a" <= c <= "z" or "A" <= c <= "Z":
                out.append(c.lower())
                self.pos += 1
                continue
            if c.isalpha():
                raise Unsupported("a non-ASCII month name")
            break
        m = _month_by_name("".join(out))
        if m is None:
            raise _Bad("Invalid month")
        return m

    def skip_word(self):
        while self.pos < len(self.s) and ("a" <= self.s[self.pos] <= "z" or "A" <= self.s[self.pos] <= "Z"):
            self.pos += 1

    def tz_off(self):
        c = self.ch()
        if c == "Z":
            self.tz_offset = 0
            return
        if c not in "+-":
            raise _Bad("Unexpected tz offset char")
        hr = self.parse_int(1)
        mn = 0
        if self.pos < len(self.s):
            c2 = self.s[self.pos]
            if c2 == ":":
                self.pos += 1
                mn = self.parse_int(1)
            elif "0" <= c2 <= "9":
                mn = self.parse_int(1)
        off = hr * 3600 + mn * 60
        self.tz_offset = -off if c == "-" else off

    def tz_nm(self):
        out = []
        while self.pos < len(self.s):
            c = self.s[self.pos]
            if c.isascii() and (c.isalnum() or c in "+-_"):
                out.append(c)
                self.pos += 1
            else:
                break
        self.tz_name = "".join(out)

    def run(self):
        p, s = self.pattern, self.s
        skipped = False
        i = 0
        while i < len(p):
            c = p[i]
            n = 1
            while i + 1 < len(p) and p[i + 1] == c:
                i += 1
                n += 1
            if c == "Y":
                y = self.parse_int(n)
                self.year = y + 2000 if y < 30 else (y + 1900 if y < 100 else y)
            elif c == "M":
                if n in (3, 4):
                    self.mon = self.parse_mon()
                else:
                    m = self.parse_int(n)
                    if not 1 <= m <= 12:
                        raise _Bad("month")
                    self.mon = m
            elif c == "D":
                if n != 3:
                    self.day = self.parse_int(n)
                else:
                    self.day = self.parse_int(1)
                    self.skip_word()
            elif c in "hk":
                self.hour = self.parse_int(n)
            elif c == "m":
                self.min = self.parse_int(n)
            elif c == "s":
                self.sec = self.parse_int(n)
            elif c == "S":
                if not skipped:
                    self.sec = self.parse_int(n)
            elif c in "aA":
                if self.pos >= len(s):
                    raise _Bad("end of string")
                ap = s[self.pos]
                self.pos += n
                if ap in "Pp":
                    if self.hour < 12:
                        self.hour += 12
                elif self.hour == 12:
                    self.hour = 0
            elif c == "W":
                self.skip_word()
            elif c in "fF":
                if not (c == "F" and skipped):
                    self.ns = 0
                    tenth = 100000000
                    while True:
                        d = self.opt_digit()
                        if d < 0:
                            break
                        self.ns += tenth * d
                        tenth //= 10
            elif c == "z":
                if n == 1:
                    self.tz_off()
                else:
                    self.tz_nm()
            elif c == "'":
                if n == 2:
                    if self.ch() != "'":
                        raise _Bad("Expected single quote")
                else:
                    # n is odd here only for a literal: Java steps one pattern char at a time
                    if n != 1:
                        raise Unsupported("a pattern with runs of quotes")
                    while True:
                        i += 1
                        if i >= len(p):
                            raise _Bad("unterminated literal")
                        exp = p[i]
                        if exp == "'":
                            break
                        if self.ch() != exp:
                            raise _Bad("literal")
            else:
                if n != 1:
                    raise Unsupported("a pattern repeating a literal character")
                # as Java: a literal second to last in the input is never read
                if self.pos + 1 < len(s):
                    match = s[self.pos]
                    self.pos += 1
                else:
                    match = None
                if i + 1 < len(p) and p[i + 1] in "FS":
                    if match != c:
                        skipped = True
                        self.pos -= 1  # also when nothing was read, as Java does
                        if self.pos < 0:
                            raise Unsupported("a pattern position before the input")
                        i += 1
                        continue
                skipped = False
                if match != c:
                    raise _Bad(f"Expected {c!r}")
            i += 1


def _date(y: int, m, d: int) -> dt.date:
    if m is None:
        raise _Bad("no month")
    try:
        return dt.date(y, m, d)
    except ValueError as e:
        raise _Bad(str(e)) from e


def _time(p: _Parser) -> Time:
    if not (0 <= p.hour <= 23 and 0 <= p.min <= 59 and 0 <= p.sec <= 59 and 0 <= p.ns <= 999_999_999):
        raise _Bad("time")
    return Time(p.hour, p.min, p.sec, p.ns)


def _parse(kind: str, s: str, pattern: str, checked, tz=None):
    p = _Parser(pattern, s)
    try:
        p.run()
        if kind == "Date":
            return _date(p.year, p.mon, p.day)
        if kind == "Time":
            return _time(p)
        return _parsed_datetime(p, tz)
    except (_Bad, ArgErr) as e:
        if rt.truth(checked):
            raise ParseErr(f"{kind}: {s!r}: {e}") from None
        return None


def _parsed_datetime(p: _Parser, def_tz: str) -> DateTime:
    d = _date(p.year, p.mon, p.day)
    t = _time(p)
    if p.ns % 1000:
        raise Unsupported("a DateTime with nanoseconds")
    def_name = rt.tz_name(def_tz)
    wall = dt.datetime(d.year, d.month, d.day, t.hour, t.minute, t.second, t.nanos // 1000)
    if p.tz_name is not None:
        info = rt.tz_info(def_name)
        abbrs = {wall.replace(tzinfo=info).tzname(), wall.replace(tzinfo=info, fold=1).tzname()}
        if p.tz_name == def_name:
            tz = def_name
        elif p.tz_name in abbrs:
            raise Unsupported("a time zone given by its abbreviation (Fantom matches the year's rule)")
        else:
            try:
                if p.tz_name != "UTC" and not any(ch.islower() for ch in p.tz_name):
                    raise ParseErr(p.tz_name)  # an abbreviation: Fantom's own zone database decides
                tz = rt.tz_name(p.tz_name)
            except ParseErr:
                raise Unsupported(f"time zone {p.tz_name!r} (Fantom falls back to the default zone)") from None
    elif p.tz_offset is not None:
        local = rt.make_datetime(d, t, def_name)
        if int(local.dt.utcoffset().total_seconds()) != p.tz_offset:
            raise Unsupported("a DateTime whose offset is not the default zone's (a fixed GMT+/- zone)")
        return local
    else:
        tz = def_name
    if p.tz_offset is None:
        return rt.make_datetime(d, t, tz)
    utc = (wall - dt.timedelta(seconds=p.tz_offset)).replace(tzinfo=dt.timezone.utc)
    out = DateTime(utc, tz)
    if out.dt.replace(tzinfo=None) != wall:
        raise Unsupported(f"offset {p.tz_offset}s does not match {tz} at {wall}")
    return out


@axfn()
def parseDate(val, pattern="YYYY-MM-DD", checked=True):
    return _parse("Date", need(val, str, "Str"), need(pattern, str, "Str"), checked)


@axfn()
def parseTime(val, pattern="hh:mm:SS", checked=True):
    return _parse("Time", need(val, str, "Str"), need(pattern, str, "Str"), checked)


@axfn()
def parseDateTime(val, pattern="YYYY-MM-DD'T'hh:mm:SS.FFFFFFFFFz zzzz", tz=None, checked=True):
    zone = rt.DEFAULT_TZ if tz is None else need(tz, str, "Str")
    rt.tz_name(zone)  # TimeZone.fromStr(tz) raises before parsing
    return _parse("DateTime", need(val, str, "Str"), need(pattern, str, "Str"), checked, zone)


# --- numbers: NumPattern, NumDigits, FanNum.toLocale ----------------------------------------------


class _NumPattern:
    def __init__(self, s: str):
        group = None  # Integer.MAX_VALUE
        opt_int, comma, decimal = True, False, False
        min_int = min_frac = max_frac = 0
        last = ""
        for c in s:
            if c == ",":
                comma = True
                group = 0
            elif c == "0":
                if decimal:
                    min_frac += 1
                    max_frac += 1
                else:
                    min_int += 1
                    if comma:
                        group += 1
            elif c == "#":
                if decimal:
                    max_frac += 1
                elif comma:
                    group += 1
            elif c == ".":
                decimal = True
                opt_int = last == "#"
            else:
                raise Unsupported(f"invalid number pattern char {c!r} (Fantom falls back to toStr)")
            last = c
        if not decimal:
            opt_int = last == "#"
        if group == 0:
            raise Unsupported("a number pattern with a zero grouping size (a Java ArithmeticException)")
        self.group, self.opt_int = group, opt_int
        self.min_int, self.min_frac, self.max_frac = min_int, min_frac, max_frac


def _plain(f: float) -> str:
    """Double.toString, or for its exponent form DecimalFormat("0.#########")
    where that needs no rounding (the shortest repr has at most 9 decimals)."""
    import decimal

    s = rt.java_double(f)
    if "E" not in s:
        return s
    d = decimal.Decimal(repr(f))
    if d.as_tuple().exponent < -9:
        raise Unsupported("formatting a number that DecimalFormat would round")
    out = format(d, "f")
    if "." in out:
        out = out.rstrip("0").rstrip(".")
    return out


class _NumDigits:
    def __init__(self, src):
        self.negative = False
        if isinstance(src, int):
            if src < 0:
                self.negative = True
                src = -src
            s = str(src)
            self.digits = list(s)
            self.size = self.decimal = len(s)
            return
        s = src
        self.digits = ["\0"] * (len(s) + 16)
        self.size = 0
        exp_pos = -1
        self.decimal = -99
        for i, c in enumerate(s):
            if c == "-":
                self.negative = True
                continue
            if c == ".":
                self.decimal = i - 1 if self.negative else i
                continue
            if c in "eE":
                exp_pos = i
                break
            self.digits[self.size] = c
            self.size += 1
        if self.decimal < 0:
            self.decimal = self.size
        elif self.size > self.decimal and self.digits[self.size - 1] == "0":
            self.size -= 1
        if exp_pos >= 0:
            raise Unsupported("formatting a number in exponent form")


    def frac_size(self) -> int:
        return self.size - self.decimal

    def zero_int(self) -> bool:
        return all(self.digits[i] == "0" for i in range(self.decimal))

    def zero_frac(self, max_frac: int) -> bool:
        until = self.decimal + max_frac
        if until >= len(self.digits):
            return True
        return all(self.digits[i] == "0" for i in range(self.decimal, until))

    def round(self, max_frac: int):
        if self.frac_size() <= max_frac:
            return
        if self.digits[self.decimal + max_frac] >= "5":
            i = self.decimal + max_frac - 1
            while True:
                if i < 0:
                    raise Unsupported("rounding into an empty integer part (a Java index error)")
                if self.digits[i] < "9":
                    self.digits[i] = chr(ord(self.digits[i]) + 1)
                    break
                self.digits[i] = "0"
                i -= 1
                if i < 0:
                    if self.size + 1 > len(self.digits):
                        raise Unsupported("rounding past the digit buffer")
                    self.digits[1:self.size + 1] = self.digits[0:self.size]
                    self.digits[0] = "1"
                    self.size += 1
                    self.decimal += 1
                    break
        self.size = self.decimal + max_frac
        while self.size - 1 >= 0 and self.digits[self.size - 1] == "0" and self.size > self.decimal:
            self.size -= 1


def _fan_num(p: _NumPattern, d: _NumDigits) -> str:
    rt.locale("number formatting")
    out: list[str] = []
    if d.negative:
        out.append(_EN["minus"])
    d.round(p.max_frac)
    start = 0
    if p.opt_int and d.zero_int():
        start = d.decimal
    if p.min_frac == 0 and d.zero_frac(p.max_frac):
        d.size = d.decimal
    for _ in range(p.min_int - d.decimal):
        out.append("0")
    decimal = False
    i = start
    while i < d.size:
        if i < d.decimal:
            if p.group is not None and (d.decimal - i) % p.group == 0 and i > 0:
                out.append(_EN["grouping"])
        else:
            if i == d.decimal and p.max_frac > 0:
                out.append(_EN["decimal"])
                decimal = True
            if i - d.decimal >= p.max_frac:
                break
        out.append(d.digits[i])
        i += 1
    for _ in range(p.min_frac - d.frac_size()):
        if not decimal:
            out.append(_EN["decimal"])
            decimal = True
        out.append("0")
    return "".join(out) or "0"


def int_to_locale(v: int, pattern: str | None) -> str:
    if pattern == "B":
        raise Unsupported("the bytes pattern 'B'")
    if pattern is None:
        pattern = _en("int", "the default integer pattern")
    return _fan_num(_NumPattern(pattern), _NumDigits(v))


def float_to_locale(f: float, pattern: str | None) -> str:
    if math.isnan(f):
        return _en("nan", "NaN's symbol")
    if math.isinf(f):
        return _en("posInf" if f > 0 else "negInf", "infinity's symbol")
    if f == 0.0:
        f = 0.0
    if pattern is None:
        if abs(f) >= 100.0:
            return int_to_locale(_java_round(f), None)
        pattern = _default_float_pattern(f)
    return _fan_num(_NumPattern(pattern), _NumDigits(_plain(f)))


def _java_round(f: float) -> int:
    r = math.floor(f + 0.5)  # Math.round, which saturates at the long range
    return max(-(2**63), min(2**63 - 1, int(r)))


def _default_float_pattern(f: float) -> str:
    a = abs(f)
    fa = math.floor(a)
    if fa >= 10.0:
        return "#0.0#"
    if fa >= 1.0:
        return "#0.0##"
    frac = a - fa
    for lim, pat in ((0.00000001, "0.0"), (0.0000001, "0.0000000##"), (0.000001, "0.000000##"),
                     (0.00001, "0.00000##"), (0.0001, "0.0000##"), (0.001, "0.000##")):
        if frac < lim:
            return pat
    return "0.0##"


# --- haystack NumberFormat ----------------------------------------------------------------------------


def _is_pat(c: str) -> bool:
    return c in "#0.,"


def _num_format(num: Number, src: str | None) -> str:
    f = num.val
    if math.isnan(f) or math.isinf(f):
        return float_to_locale(f, None)
    unit = U.find(num.unit) if num.unit is not None else None
    if num.unit is not None and unit is None:
        raise Unsupported(f"formatting a number with unit {num.unit!r} (not in the unit database)")
    if src is None:
        if unit is not None and unit.name in ("hour", "minute", "second", "millisecond", "nanosecond"):
            return _format_duration(num)
        if unit is not None:
            rt.locale("a unit's default number pattern")
            pat = _NUMBER_PATTERNS.get(unit.name)
            if pat is not None:
                return _num_format(num, pat)
        pos_pre, pos_suf, neg_pre, neg_suf, float_pat = "", "U", "-", "U", None
    else:
        if src == "B":
            raise Unsupported("the bytes pattern 'B'")
        a = 0
        while a < len(src) and not _is_pat(src[a]):
            a += 1
        b = a
        while b < len(src) and _is_pat(src[b]):
            b += 1
        float_pat = src[a:b]
        if float_pat == "":
            raise Unsupported("a number pattern without digits")

        def prefix(s):
            c = 0
            while c < len(s) and not _is_pat(s[c]):
                c += 1
            return s[:c]

        def suffix(s):
            c = len(s) - 1
            while c >= 0 and not _is_pat(s[c]):
                c -= 1
            return s[c + 1:]

        if ";" not in src:
            pos_pre, pos_suf = prefix(src), suffix(src)
            if "U" not in pos_pre and "U" not in pos_suf:
                pos_suf += "U"
            neg_pre, neg_suf = "-" + pos_pre, pos_suf
        else:
            k = src.index(";")
            pp, np_ = src[:k].strip(), src[k + 1:].strip()
            pos_pre, pos_suf, neg_pre, neg_suf = prefix(pp), suffix(pp), prefix(np_), suffix(np_)
    neg = f < 0
    if neg:
        f = -f
    if rt.n_is_int(num):
        if abs(f) >= 2**63:
            raise Unsupported("a number too large for a long")
        body = int_to_locale(int(f), float_pat)
    else:
        body = float_to_locale(f, float_pat)

    def add(p: str) -> str:
        out = []
        for ch in p:
            if ch == "U":
                if num.unit is not None:
                    sym = unit.symbol
                    out.append(sym.removeprefix("_"))
            else:
                out.append(ch)
        return "".join(out)

    return add(neg_pre if neg else pos_pre) + body + add(neg_suf if neg else pos_suf)


_NS = {"hour": 3_600_000_000_000, "minute": 60_000_000_000, "second": 1_000_000_000, "millisecond": 1_000_000,
       "nanosecond": 1}


def _format_duration(num: Number) -> str:
    unit = U.find(num.unit)
    x = num.val * float(_NS[unit.name])
    if abs(x) >= 2**63:
        raise Unsupported("a duration too large for a long")
    ticks = int(x)
    a = abs(ticks)
    if ticks == 0:
        return "0"
    if a < 1_000_000:
        raise Unsupported("Duration.toLocale below 1ms")
    for lim, div, key in ((1_000_000_000, 1_000_000, "msAbbr"), (60_000_000_000, 1_000_000_000, "secAbbr"),
                          (3_600_000_000_000, 60_000_000_000, "minAbbr"),
                          (86_400_000_000_000, 3_600_000_000_000, "hourAbbr")):
        if a < lim:
            return float_to_locale(float(ticks) / float(div), "0.##") + _en(key, "a duration's unit")
    return float_to_locale(float(ticks) / 86_400_000_000_000.0, "0.##") + _en("dayAbbr", "a duration's unit")


# --- format ----------------------------------------------------------------------------------------


@axfn()
def format_(val, pattern=None):
    if pattern is not None:
        pattern = need(pattern, str, "Str")
    if val is None:
        return "null"
    if isinstance(val, bool):
        if pattern is not None:
            raise Unsupported("Bool.toLocale with a pattern")
        return _en("boolTrue" if val else "boolFalse", "Bool.toLocale")
    if isinstance(val, Number):
        return _num_format(val, pattern)
    if isinstance(val, (DateTime, dt.date, Time)):
        if pattern is None:
            key = "dateTime" if isinstance(val, DateTime) else ("date" if isinstance(val, dt.date) else "time")
            pattern = _en(key, "the default date/time pattern")
        return dt_format(val, pattern)
    if isinstance(val, str):
        if pattern is not None:
            raise Unsupported("Str.toLocale with a pattern")
        return val
    if isinstance(val, (Ref, Symbol, Uri, list)) or val is NA:
        if pattern is not None and isinstance(val, Uri):
            raise Unsupported("Uri.toLocale with a pattern")
        if isinstance(val, list):
            rt.locale("List.toStr of its items")  # items' toStr only; formatting them is not locale-free
            if not all(isinstance(x, (str, Ref, Symbol, Uri)) or x is None or isinstance(x, Number) and rt.n_is_int(x)
                       for x in val):
                raise Unsupported("format of a list of values whose toStr is not reproduced")
        return rt.to_str(val)
    if val is MARKER:
        if pattern is not None:
            raise Unsupported("Marker.toLocale with a pattern")
        return "✓"
    raise Unsupported(f"format of a {type_name(val)}")
