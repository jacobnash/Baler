"""Axon's functions for generated code, by their Axon names.

Each function is registered with @axfn and becomes an rt.Fn (so it can be
passed around as a value and called with Axon's argument rules).  Each
module's docstring says where its behaviour comes from: a port of Haxall
4.0.6's open-source implementation (AFL 3.0), or, for SkySpark-only
functions, what it was inferred from (never SkySpark's code).

LAZY holds compile-time translators for functions whose arguments Axon does
not evaluate (a filter like `readAll(site and dis=="x")`).
"""

from __future__ import annotations

from types import SimpleNamespace

from baler.axon import rt
from baler.axon.names import mangle

FUNCS: dict[str, rt.Fn] = {}
LAZY: dict = {}
# functions refused by name, with the reason the compiler gives
REFUSED: dict[str, str] = {
    "hisWrite": "writing history is not supported (Baler's Axon only reads; Haxall's hxPoint only declares "
                "the hisWrite op, and SkySpark's function has no open-source implementation)",
    "hisFindPeriods": "the shape of its period grid (value column name, duration unit, where the last period "
                      "ends) has no open-source definition",
    "hisPeriodUnion": "it works on hisFindPeriods' period grid, whose shape has no open-source definition",
    "hisPeriodIntersection": "it works on hisFindPeriods' period grid, whose shape has no open-source definition",
    "hisSlidingWindows": "its arguments (which of the two durations is the width and which the step) and "
                         "result grid have no open-source definition",
    "hisJoin": "its result grid (column names, where each input's id goes, rows missing from an input) has "
               "no open-source definition",
}
ax = SimpleNamespace()


def axfn(name: str | None = None):
    def reg(f):
        nm = name or f.__name__.rstrip("_")
        fn = rt.Fn(_checked(f, nm), nm, native=True)
        FUNCS[nm] = fn
        setattr(ax, mangle(nm), fn)
        return f
    return reg


# --- Haxall's declared parameter types ----------------------------------------------------------
#
# Haxall calls a native function's Fantom method by reflection (FantomFn.doCall:
# method.callList), so a non-null argument whose type is not the parameter's
# declared type fails before the function runs: an ArgErr ("argument type
# mismatch").  haxall_sigs.json holds the declared types, taken from
# Haxall 4.0.6's own function signatures; a function is checked when its
# Python parameters are as many as Haxall's.  Types not listed in _TYPES
# (Obj, Expr, Spec, Row, ...) are not checked.


def _types() -> dict:
    import datetime as dt

    from baler.axon.values import Ref, Symbol, Time, Uri

    return {"Number": rt.Number, "Str": str, "Bool": bool, "Dict": rt.Dict, "Grid": rt.Grid, "Fn": rt.Fn,
            "Uri": Uri, "Ref": Ref, "Symbol": Symbol, "DateTime": rt.DateTime, "Date": dt.date, "Time": Time,
            "Obj[]": list, "Str[]": list, "Ref[]": list, "Grid[]": list, "Uri[]": list, "List": list, "Obj?[]": list}


_SIGS: dict | None = None


def haxall_sig(name: str):
    global _SIGS
    if _SIGS is None:
        import json
        from pathlib import Path

        _SIGS = json.loads((Path(__file__).resolve().parents[1] / "haxall_sigs.json").read_text("utf-8"))
    return _SIGS.get(name)


def _wrong_type(v, t) -> bool:
    if v is None or v is rt.DEFAULT:
        return False
    if t is rt.Number or t is int:
        return not isinstance(v, rt.Number)
    if t is bool:
        return not isinstance(v, bool)
    if t.__name__ == "date":
        import datetime as dt
        return not isinstance(v, dt.date) or isinstance(v, dt.datetime)
    return not isinstance(v, t)


def _checked(f, name: str):
    import functools
    import inspect

    sig = haxall_sig(name)
    if not sig:
        return f
    params = [p for p in inspect.signature(f).parameters.values()
              if p.kind in (p.POSITIONAL_ONLY, p.POSITIONAL_OR_KEYWORD)]
    if len(params) != len(sig) or any(p.kind is p.VAR_POSITIONAL for p in inspect.signature(f).parameters.values()):
        return f
    table = _types()
    checks = [(i, table[t.rstrip("?")]) for i, t in enumerate(sig) if t.rstrip("?") in table]
    if not checks:
        return f

    @functools.wraps(f)
    def g(*args):
        for i, t in checks:
            if i < len(args) and _wrong_type(args[i], t):
                raise rt.ArgErr("java.lang.IllegalArgumentException: argument type mismatch")
        return f(*args)

    return g


from baler.axon.lib import core, data, grid, io, misc, more, text, uri  # noqa: F401
