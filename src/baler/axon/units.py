"""Units as Haxall 4.0.6 has them: the unit database it ships
(haxall_units.txt, the Fantom unit database) and Fantom's unit arithmetic.

A unit is identified by its symbol (the last id on its line), which is how a
Number carries it (baler.axon.values.Number.unit).  `mult` and `div` port
Fantom 1.0.83's sys::Unit.mult/div (src/sys/java/fan/sys/Unit.java,
Copyright (c) Brian Frank and Andy Frank, Academic Free License 3.0):
the product's dimension and scale are matched against every unit in the
database (scale within 1/1000); one match wins, several are resolved by name
("a_b" / "a_per_b"), none is an error.  Number's own fallbacks (a custom
"_a_b" / "_a/b" unit, F/C degree rules) are in baler.axon.rt.
"""

from __future__ import annotations

from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path

_BASES = ("kg", "m", "sec", "K", "A", "mol", "cd")


@dataclass(frozen=True)
class Unit:
    ids: tuple
    dim: tuple  # exponents of kg, m, sec, K, A, mol, cd
    scale: float = 1.0
    offset: float = 0.0

    @property
    def name(self) -> str:
        return self.ids[0]

    @property
    def symbol(self) -> str:
        return self.ids[-1]

    @property
    def dimensionless(self) -> bool:
        return not any(self.dim)


def _parse_dim(s: str) -> tuple:
    out = dict.fromkeys(_BASES, 0)
    s = s.strip()
    if not s:
        return tuple(out.values())
    for r in s.split("*"):
        r = r.strip()
        for b in ("kg", "sec", "mol", "m", "K", "A", "cd"):
            if r.startswith(b):
                out[b] = int(r[len(b):].strip())
                break
        else:
            raise ValueError(f"Bad ratio '{r}'")
    return tuple(out[b] for b in _BASES)


class _Db:
    def __init__(self):
        self.by_id: dict[str, Unit] = {}
        self.units: list[Unit] = []
        path = Path(__file__).with_name("haxall_units.txt")
        for raw in path.read_text(encoding="utf-8").splitlines():
            line = raw.strip()
            if not line or line.startswith(("//", "--")):
                continue
            parts = [p.strip() for p in line.split(";")]
            ids = tuple(i.strip() for i in parts[0].split(","))
            dim = _parse_dim(parts[1]) if len(parts) > 1 else _parse_dim("")
            scale = float(parts[2]) if len(parts) > 2 and parts[2] else 1.0
            offset = float(parts[3]) if len(parts) > 3 and parts[3] else 0.0
            self.add(Unit(ids, dim, scale, offset))

    def add(self, u: Unit) -> Unit:
        self.units.append(u)
        for i in u.ids:
            self.by_id.setdefault(i, u)
        return u


@lru_cache(maxsize=1)
def db() -> _Db:
    return _Db()


class UnitMathError(Exception):
    """Fantom's Unit.mult/div found no single unit (Number then defines a
    custom one)."""


def find(sym: str | None) -> Unit | None:
    """The unit with this id; a custom "_x" unit is defined on first use (as
    Number.loadUnit / Unit.define do: dimensionless, scale 1)."""
    if sym is None:
        return None
    d = db()
    u = d.by_id.get(sym)
    if u is None and sym.startswith("_"):
        u = d.add(Unit((sym,), _parse_dim("")))
    return u


def _approx(a: float, b: float) -> bool:
    if a == b:
        return True
    t = min(abs(a / 1e3), abs(b / 1e3))
    return abs(a - b) <= t


def _match(dim: tuple, scale: float) -> list[Unit]:
    return [u for u in db().units if u.dim == dim and _approx(u.scale, scale)]


def mult(a: Unit, b: Unit) -> Unit:
    if a.dimensionless or b.dimensionless:
        raise UnitMathError(f"Cannot compute dimensionless: {a.symbol} * {b.symbol}")
    dim = tuple(x + y for x, y in zip(a.dim, b.dim))
    ms = _match(dim, a.scale * b.scale)
    if len(ms) == 1:
        return ms[0]
    for u in ms:
        if u.name == f"{a.name}_{b.name}":
            return u
    raise UnitMathError(f"Cannot match to db: {a.symbol} * {b.symbol}")


def div(a: Unit, b: Unit) -> Unit:
    if a.dimensionless or b.dimensionless:
        raise UnitMathError(f"Cannot compute dimensionless: {a.symbol} / {b.symbol}")
    dim = tuple(x - y for x, y in zip(a.dim, b.dim))
    ms = _match(dim, a.scale / b.scale)
    if len(ms) == 1:
        return ms[0]
    for u in ms:
        if f"{a.name}_per_{b.name}" in u.name:
            return u
    raise UnitMathError(f"Cannot match to db: {a.symbol} / {b.symbol}")


def convert(val: float, frm: Unit, to: Unit) -> float:
    """Fantom Unit.convertTo (the caller checks the dimensions match)."""
    return ((val * frm.scale + frm.offset) - to.offset) / to.scale
