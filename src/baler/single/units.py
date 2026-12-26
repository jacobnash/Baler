"""Units, from the Haystack/Fantom unit database (`baler/_data/units/units.txt`, the `etc/sys/units.txt` that
Haxall and SkySpark use; Academic Free License 3.0, see NOTICE beside it). Every unit there resolves here by
any of its names or symbols, with the file's own scale and offset, so a tag value from Haxall or SkySpark
converts as it would there.

Two units convert when they are in the same section of the file. The file gives some sections the same
dimension where converting would be wrong, and the section keeps them apart:
- temperature (°F, °C, K) and temperature differential (Δ°F, Δ°C): a difference converts by the scale only;
- energy, apparent energy and reactive energy; power, apparent power and reactive power.

And four corrections to the file, each tested:
- currencies (no factors in the file) convert only to themselves: USD is never EUR;
- degree days: the file has °daysF and °daysC 1:1; a Fahrenheit degree day is 5/9 of a Celsius one;
- kW/ton has a placeholder scale of 1 beside COP and EER (the file says so in a comment): it converts only
  to itself;
- a dimensionless unit the file gives no scale (°daysC, pf, pH) converts only to itself, not 1:1 to %.
"""

from __future__ import annotations

import re
from functools import lru_cache
from pathlib import Path

import numpy as np

FILE = Path(__file__).resolve().parents[1] / "_data" / "units" / "units.txt"
NULL_SECTIONS = {"dimensionless", "currency", "cooling efficiency", "bytes"}
# spellings people type that the file doesn't hold
ALIASES = {"degF": "°F", "degC": "°C", "deg_F": "°F", "deg_C": "°C", "gpm": "gal/min", "GPM": "gal/min", "ft2": "ft²",
           "sqft": "ft²", "m2": "m²", "in_wc": "inH₂O", "inwc": "inH₂O", "inH2O": "inH₂O", "\"wc": "inH₂O",
           "m3/h": "m³/h", "m3/s": "m³/s", "btuh": "BTU/h", "btu/h": "BTU/h", "kwh": "kWh", "kw": "kW", "tons": "tonref",
           "fpm": "ft/min", "Δdeg_F": "Δ°F", "Δdeg_C": "Δ°C",
           # energy and utility spellings meters and bills use (review 4 of c20b640)
           "kvarh": "kVARh", "kVArh": "kVARh", "kvah": "kVAh", "kbtu": "kBTU", "kBtu": "kBTU", "Btu": "BTU",
           "MMBtu": "MMBTU", "mmbtu": "MMBTU", "ccf": "Ccf", "CCF": "Ccf", "therms": "therm", "lbs": "lb"}
# (never one the file has: "ton" is a mass there)


class UnitError(ValueError):
    pass


class Unit:
    __slots__ = ("dims", "names", "offset", "scale", "section", "symbol")

    def __init__(self, names, section, dims, scale, offset):
        self.names, self.section, self.dims, self.scale, self.offset = names, section, dims, scale, offset
        self.symbol = names[-1]


@lru_cache(maxsize=1)
def _db() -> tuple[dict[str, Unit], list[Unit]]:
    by: dict[str, Unit] = {}
    every: list[Unit] = []
    section, dims = "", ""
    for raw in FILE.read_text(encoding="utf-8").splitlines():
        line = raw.strip()
        if not line or line.startswith("//"):
            continue
        m = re.match(r"^--\s*(.+?)\s*\((.*)\)\s*$", line)
        if m:
            section, dims = m.group(1), m.group(2)
            continue
        parts = [p.strip() for p in line.split(";")]
        names = [n.strip() for n in parts[0].split(",") if n.strip()]
        explicit = len(parts) > 2 and parts[2] != ""
        u = Unit(names, section, parts[1] if len(parts) > 1 and parts[1] else dims,
                 float(parts[2]) if explicit else 1.0, float(parts[3]) if len(parts) > 3 and parts[3] else 0.0)
        every.append(u)
        for n in names:
            by.setdefault(n, u)
    return by, every


@lru_cache(maxsize=1)
def _isolated() -> set[str]:
    """Symbols that convert only to themselves (the corrections in the module docstring)."""
    out = {"kW/ton"}
    for raw in FILE.read_text(encoding="utf-8").splitlines():
        line = raw.strip()
        if line.startswith("--"):
            sec = re.match(r"^--\s*(.+?)\s*\(", line).group(1)
            continue
        if not line or line.startswith("//"):
            continue
        parts = [p.strip() for p in line.split(";")]
        names = [n.strip() for n in parts[0].split(",") if n.strip()]
        if sec == "currency" or (sec in NULL_SECTIONS and not (len(parts) > 2 and parts[2])):
            out.update(names)
    out.discard("unitless")
    out -= {"°daysC", "°daysF"}  # these two convert to each other, by the correction below
    return out


DEGREE_DAYS = {"°daysC": 1.0, "°daysF": 5 / 9}


def unit(u: str | None) -> Unit | None:
    """The unit a name, symbol or common spelling stands for; None for no unit or one not in the database."""
    if u is None or u == "":
        return None
    by = _db()[0]
    return by.get(u) or by.get(ALIASES.get(u, "")) or _folded().get(u.strip().lower())


@lru_cache(maxsize=1)
def _folded() -> dict[str, Unit]:
    """Names and aliases by their lower case, where that is unambiguous (review L12: "Btu/h", "°c", "DEGF" were
    unknown; "mW" and "MW" fold together, so neither is taken this way)."""
    by = _db()[0]
    seen: dict[str, set] = {}
    for k, v in list(by.items()) + [(k, by[v]) for k, v in ALIASES.items() if v in by]:
        seen.setdefault(k.lower(), set()).add(id(v))
    out = {}
    for k, v in list(by.items()) + [(k, by[v]) for k, v in ALIASES.items() if v in by]:
        if len(seen[k.lower()]) == 1:
            out[k.lower()] = v
    return out


def name(u: str | None) -> str | None:
    """The unit's symbol (aliases and long names folded: fahrenheit -> °F), or the text as given if unknown."""
    if u is None or u == "":
        return None
    got = unit(u)
    return got.symbol if got else u


def dimension(u: str | None) -> str | None:
    """What the unit measures: its section of the database ("temperature", "power", ...); the unit itself
    when it isn't in the database; None for no unit."""
    if u is None or u == "":
        return None
    got = unit(u)
    if not got:
        return u
    if got.symbol in DEGREE_DAYS:
        return "degree days"
    return f"{got.section}:{got.symbol}" if got.symbol in _isolated() else got.section


def compatible(a: str | None, b: str | None) -> bool:
    return dimension(a) == dimension(b)


def factor(frm: str | None, to: str | None) -> tuple[float, float]:
    """(scale, offset) with to_value = from_value * scale + offset. UnitError when they measure different things."""
    a, b = unit(frm), unit(to)
    if (a is None and b is None and name(frm) == name(to)) or (a is not None and a is b):
        return 1.0, 0.0
    if a is None or b is None or dimension(frm) != dimension(to):
        raise UnitError(f"{frm or 'no unit'} doesn't convert to {to or 'no unit'}"
                        + (f" ({dimension(frm)} against {dimension(to)})" if frm and to else ""))
    if a.symbol in DEGREE_DAYS:
        return DEGREE_DAYS[a.symbol] / DEGREE_DAYS[b.symbol], 0.0
    return a.scale / b.scale, (a.offset - b.offset) / b.scale


def convert(values, frm: str | None, to: str | None):
    """`values` (a number or an array) from `frm` to `to`."""
    s, o = factor(frm, to)
    if s == 1.0 and o == 0.0:
        return values
    return values * s + o if isinstance(values, (int, float)) else np.asarray(values, dtype=float) * s + o


def difference(u: str | None) -> str | None:
    """The unit of a difference of two values in `u`: Δ°F for °F, Δ°C for °C, ΔK for K; else `u` itself.
    Subtracting two temperatures gives a temperature difference, which converts without the offset."""
    n = name(u)
    return {"°F": "Δ°F", "°C": "Δ°C", "K": "ΔK"}.get(n, n)


def count() -> tuple[int, int]:
    """(units, names) in the database."""
    by, every = _db()
    return len(every), len(by)
