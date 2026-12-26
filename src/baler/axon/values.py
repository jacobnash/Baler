"""Axon literal values as the tokenizer produces them.

Plain Python types where they fit (str, bool, None, datetime.date); small immutable classes for the Haystack kinds that have no
Python equivalent.  Formatting follows zinc, which is how Haxall's tests
write expected values.
"""

from __future__ import annotations

import datetime as dt
import json
import math
from dataclasses import dataclass


@dataclass(frozen=True)
class Number:
    """A Haystack Number: a float with an optional unit (the unit's symbol)."""

    val: float
    unit: str | None = None

    def zinc(self) -> str:
        v = self.val
        if math.isnan(v):
            s = "NaN"
        elif math.isinf(v):
            s = "INF" if v > 0 else "-INF"
        elif v == int(v) and abs(v) < 1e15:
            s = str(int(v))
        else:
            s = repr(v)
        return s + (self.unit or "")


@dataclass(frozen=True)
class Ref:
    id: str
    dis: str | None = None

    def zinc(self) -> str:
        return "@" + self.id


@dataclass(frozen=True)
class Symbol:
    name: str

    def zinc(self) -> str:
        return "^" + self.name


@dataclass(frozen=True)
class Uri:
    val: str

    def zinc(self) -> str:
        # Fantom Uri.toCode (Uri.java), which Haxall's ZincWriter and toAxonCode
        # use: \n \r \f \t ` and $ escaped; a Fantom Uri keeps its own
        # backslash escapes, such as "\\:", in its text
        esc = {"\n": "\\n", "\r": "\\r", "\f": "\\f", "\t": "\\t", "`": "\\`", "$": "\\$"}
        return "`" + "".join(esc.get(c, c) for c in self.val) + "`"


@dataclass(frozen=True)
class Time:
    """A time of day to the nanosecond, as Fantom's Time holds it (Python's
    datetime.time stops at microseconds). `nanos` is 0..999_999_999."""

    hour: int
    minute: int
    second: int = 0
    nanos: int = 0

    def __post_init__(self):
        if not (0 <= self.hour <= 23 and 0 <= self.minute <= 59 and 0 <= self.second <= 59
                and 0 <= self.nanos <= 999_999_999):
            raise ValueError(f"invalid time {self.hour}:{self.minute}:{self.second}.{self.nanos}")

    def zinc(self) -> str:
        """Fantom's Time.toStr, "hh:mm:ss.FFFFFFFFF": the fraction without
        trailing zeros, and no dot when it is zero (checked in haxall:side)."""
        s = f"{self.hour:02d}:{self.minute:02d}:{self.second:02d}"
        if self.nanos:
            s += "." + f"{self.nanos:09d}".rstrip("0")
        return s

    def to_py(self) -> dt.time:
        """datetime.time, which truncates to the microsecond."""
        return dt.time(self.hour, self.minute, self.second, self.nanos // 1000)


class Unsupported(NotImplementedError):
    """Baler does not reproduce what Axon does here (re-exported as
    baler.axon.rt.Unsupported)."""


def date_str(d: dt.date) -> str:
    """Fantom Date.toStr ("YYYY-MM-DD") for the years where that is ISO;
    Fantom does not pad a year below 1000, so those are refused."""
    if not 1000 <= d.year <= 9999:
        raise Unsupported(f"text of a date in year {d.year} (Fantom's year format not reproduced)")
    return d.isoformat()


@dataclass(frozen=True)
class DateSpan:
    """An inclusive range of dates; `kind` is "month" for a YYYY-MM literal."""

    start: dt.date
    end: dt.date
    kind: str = "range"

    @staticmethod
    def month(year: int, month: int) -> DateSpan:
        nxt = dt.date(year + (month == 12), month % 12 + 1, 1)
        return DateSpan(dt.date(year, month, 1), nxt - dt.timedelta(days=1), "month")

    def zinc(self) -> str:
        if self.kind == "month":
            return f'DateSpan("{date_str(self.start)},month")'
        return f'DateSpan("{date_str(self.start)},{date_str(self.end)}")'


class _Singleton:
    __slots__ = ("code", "name")

    def __init__(self, name, code):
        self.name, self.code = name, code

    def __repr__(self):
        return self.name

    def zinc(self) -> str:
        return self.code


MARKER = _Singleton("Marker", "M")
REMOVE = _Singleton("Remove", "R")   # a dict's "-tag" (Haxall's None.val in a dict literal)
NA = _Singleton("NA", "NA")


def to_zinc(v) -> str:
    if v is None:
        return "N"
    if v is True:
        return "T"
    if v is False:
        return "F"
    if isinstance(v, str):
        return json.dumps(v, ensure_ascii=False)
    if isinstance(v, dt.date):
        return date_str(v)
    if isinstance(v, list):
        return "[" + ", ".join(to_zinc(x) for x in v) + "]"
    if isinstance(v, dict):
        return "{" + ", ".join(k if x is MARKER else f"{k}:{to_zinc(x)}" for k, x in v.items()) + "}"
    return v.zinc()
