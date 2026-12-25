"""Smaller Axon functions: tag names, refs and symbols, relative display
names, coordinates, type names and grid helpers.

A port of Haxall 4.0.6's AxonFuncs (toTagName, parseRef, parseSymbol,
refProjName, relDis, dis, coord*, debugType, isHisGrid, streamCol,
callByName), HxFuncs.fan readByIds, haystack Etc.fan toTagName/relDis, Coord.fan,
Symbol.parse, xeto Ref, and Fantom 1.0.83's Str.fromDisplayName.
Copyright (c) SkyFoundry LLC, Brian Frank and Andy Frank; Academic Free
License 3.0 (see ../HAXALL_LICENSE).
"""

from __future__ import annotations

import inspect
import math
import re
from dataclasses import dataclass

from baler.axon import rt
from baler.axon.lib import FUNCS, axfn
from baler.axon.lib.core import Stream, isTagName, need, to_int
from baler.axon.rt import (
    ArgErr,
    AxonErr,
    CastErr,
    Dict,
    Grid,
    IndexErr,
    Number,
    ParseErr,
    Unsupported,
    type_name,
)
from baler.axon.values import Ref, Symbol


def _asc_upper(c: str) -> bool:
    return "A" <= c <= "Z"


def _asc_alnum(c: str) -> bool:
    return c.isascii() and c.isalnum()


def _from_display_name(s: str) -> str:
    if not s:
        return ""
    c = s[0]
    c2 = s[1] if len(s) > 1 else ""
    if _asc_upper(c) and not _asc_upper(c2):
        c = c.lower()
    out = [c]
    last = c
    for c in s[1:]:
        if c != " ":
            if last == " " and "a" <= c <= "z":
                c = c.upper()
            out.append(c)
        last = c
    return "".join(out)


@axfn()
def toTagName(n):
    n = need(n, str, "Str")
    if any(ord(c) > 0xFFFF for c in n):
        raise Unsupported("toTagName of text outside the BMP")
    if isTagName(n):
        return n
    if not n:
        raise ArgErr("string is empty")
    if len(n) >= 2 and _asc_upper(n[0]) and _asc_upper(n[1]):
        x, caps = [], True
        for ch in n:
            if caps and _asc_upper(ch):
                x.append(ch.lower())
            else:
                caps = False
                x.append(ch)
        n = "".join(x)
    n = _from_display_name(n)
    buf: list[str] = []
    for i, ch in enumerate(n):
        if _asc_alnum(ch) or ch == "_":
            if not buf:
                if ch.isdigit() or (ch == "_" and (len(n) == 1 or not _asc_alnum(n[1]))):
                    buf += ["v", ch]
                elif _asc_upper(ch):
                    buf.append(ch.lower())
                else:
                    buf.append(ch)
            else:
                buf.append(ch)
        elif ch in ".-/":
            if not buf:
                buf.append("v")
            if i < len(n) - 1:
                buf.append("_")
    return "".join(buf) if buf else "v"


_ID_CHAR = re.compile(r"[A-Za-z0-9_:\-.~]")


def _ref_make(s: str, dis) -> Ref:
    if not s:
        raise ParseErr("Invalid Ref id (empty string): ")
    for c in s:
        if not _ID_CHAR.fullmatch(c):
            raise ParseErr(f"Invalid Ref id (invalid char): {s}")
    return Ref(s, dis)


@axfn()
def parseRef(val, dis=None, checked=True):
    s = need(val, str, "Str")
    if isinstance(dis, bool):
        # the 3.0.13 signature parseRef(val, checked): Ref.fromStr
        try:
            return _ref_make(s, None)
        except ParseErr:
            if dis:
                raise
            return None
    try:
        if not s:
            raise IndexErr("0")
        if s[0] == "@":
            s = s[1:]
        if dis is not None and not isinstance(dis, str):
            raise CastErr(f"{type_name(dis)} cannot be cast to Str")
        return _ref_make(s, dis)
    except AxonErr:
        if rt.truth(checked):
            raise
        return None


@axfn()
def refProjName(ref, checked=True):
    r = need(ref, Ref, "Ref")
    toks = r.id.split(":") if ":" in r.id else None
    if toks is not None and len(toks) == 4 and toks[0] == "p" and toks[2] == "r":
        return toks[1]
    if rt.truth(checked):
        raise ArgErr(f"Ref is not project record: @{r.id}")
    return None


def _tag_char(c: str) -> bool:
    return _asc_alnum(c) or c == "_"


def _symbol(s: str) -> Symbol:
    if not s:
        raise ParseErr("empty str")
    if not ("a" <= s[0] <= "z"):
        raise ParseErr(f"invalid start char: {s}")
    colon = dot = dash = -1
    for i, c in enumerate(s):
        if c == ":":
            if colon >= 0:
                raise ParseErr(f"too many colons: {s}")
            colon = i
        elif c == ".":
            if dot >= 0:
                raise ParseErr(f"too many dots: {s}")
            dot = i
        elif c == "-":
            dash = i
        elif not _tag_char(c):
            raise ParseErr(f"invalid char: {s}")
    if dot > 0:
        raise ParseErr(f"compose symbols deprecated: {s}")
    if colon > 0:
        for part in (s[:colon], s[colon + 1:]):
            if not part:
                raise Unsupported("a key symbol with an empty part (a Fantom index error)")
            if not ("a" <= part[0] <= "z") or not _tag_char(part[-1]):
                raise ParseErr(f"invalid name part: {s}")
        return Symbol(s)
    if dash > 0:
        raise Unsupported("conjunct symbols (ConjunctSymbol's checks are not reproduced)")
    return Symbol(s)


@axfn()
def parseSymbol(val, checked=True):
    s = need(val, str, "Str")
    try:
        return _symbol(s)
    except ParseErr:
        if rt.truth(checked):
            raise
        return None


_SPACE = " \t\n\r\x0c"


def _fan_split(s: str) -> list[str]:
    """Fantom Str.split() with no separator: on whitespace, trimmed."""
    out, cur = [], []
    s = s.strip("".join(chr(i) for i in range(33)))
    if not s:
        return [""]
    for c in s:
        if c in _SPACE:
            if cur:
                out.append("".join(cur))
                cur = []
        else:
            cur.append(c)
    out.append("".join(cur))
    return out


@axfn()
def relDis(parent, child):
    p = _dis_of(parent)
    c = _dis_of(child)
    if any(ch < " " and ch not in _SPACE for ch in p + c):
        raise Unsupported("relDis of text with control characters (Str.split/trim)")
    ps, cs = _fan_split(p), _fan_split(c)
    m = min(len(ps), len(cs))
    i = 0
    while i < m and ps[i] == cs[i]:
        i += 1
    if i == 0 or i >= len(cs):
        return c
    dis = " ".join(cs[i:])
    if len(dis) > 2 and dis[0] in ":-•":
        dis = dis[1:].strip("".join(chr(i) for i in range(33)))
    return dis


def _dis_of(v) -> str:
    if isinstance(v, Dict):
        return _dict_dis(v)
    return need(v, str, "Str")


def _dict_dis(d: Dict) -> str:
    v = d.get("dis")
    if isinstance(v, str):
        return v
    raise Unsupported("the display name of a dict without a dis Str (Dict.dis's fallbacks)")


@axfn()
def dis(dict_, name=None, def_=""):
    if dict_ is None:
        return "null"
    d = need(dict_, Dict, "Dict")
    if name is None:
        return _dict_dis(d)
    raise Unsupported("dis of a named tag (Etc.valToDis)")


# --- Coord -------------------------------------------------------------------------------------------


@dataclass(frozen=True)
class Coord:
    ulat: int
    ulng: int
    AXON_TYPE = "Coord"

    def axon_zinc(self) -> str:
        return f"C({_u_str(self.ulat)},{_u_str(self.ulng)})"

    def axon_str(self) -> str:
        return self.axon_zinc()


def _u_str(ud: int) -> str:
    s = ""
    if ud < 0:
        s, ud = "-", -ud
    if ud < 1_000_000:
        from baler.axon.lib.text import float_to_locale

        with rt.use_locale("en-US"):
            return s + float_to_locale(ud / 1_000_000.0, "0.0#####")
    x = str(ud)
    dot = len(x) - 6
    end = len(x)
    while end > dot + 1 and x[end - 1] == "0":
        end -= 1
    return s + x[:dot] + "." + x[dot:end]


def _f_to_int(f: float) -> int:
    if math.isnan(f) or math.isinf(f):
        raise Unsupported("a coordinate that is not finite")
    return int(f)


@axfn()
def coord(lat, lng):
    ulat = _f_to_int(need(lat, Number, "Number").val * 1_000_000.0)
    ulng = _f_to_int(need(lng, Number, "Number").val * 1_000_000.0)
    if not -90_000_000 <= ulat <= 90_000_000:
        raise ArgErr("Invalid lat > +/- 90")
    if not -180_000_000 <= ulng <= 180_000_000:
        raise ArgErr("Invalid lng > +/- 180")
    return Coord(ulat, ulng)


@axfn()
def coordLat(c):
    return Number(need(c, Coord, "Coord").ulat / 1_000_000.0)


@axfn()
def coordLng(c):
    return Number(need(c, Coord, "Coord").ulng / 1_000_000.0)


# --- types and grids -----------------------------------------------------------------------------------

_QNAMES = {"Number": "haystack::Number", "Str": "sys::Str", "Bool": "sys::Bool", "Date": "sys::Date",
           "Time": "sys::Time", "DateTime": "sys::DateTime", "Uri": "sys::Uri"}


@axfn()
def debugType(val):
    if val is None:
        return "null"
    q = _QNAMES.get(type_name(val))
    if q is None:
        raise Unsupported(f"debugType of a {type_name(val)} (its Fantom implementation class)")
    return q


@axfn()
def isHisGrid(val):
    if not isinstance(val, Grid):
        return False
    return (len(val.cols) >= 2 and val.cols[0].name == "ts" and isinstance(val.meta.get("hisStart"), rt.DateTime)
            and isinstance(val.meta.get("hisEnd"), rt.DateTime))


@axfn()
def streamCol(grid, col):
    g = need(grid, Grid, "Grid")
    name = col.name if isinstance(col, rt.Col) else rt.to_str(col)
    if g.col(name) is None:
        raise rt.UnknownNameErr(name)
    return Stream(lambda: (r.get(name) for r in g.rows))


@axfn()
def readByIds(ids, checked=True):
    from baler.axon.lib.data import dicts_grid, read_by_id

    refs = [need(x, Ref, "Ref") for x in need(ids, list, "List")]
    recs = [read_by_id(r, rt.truth(checked)) for r in refs]
    if any(r is None for r in recs):
        raise Unsupported("readByIds with missing records (the grid's null rows)")
    if not recs:
        return Grid([rt.Col("empty")], [])  # Etc.emptyGrid, as Haxall returns it
    return dicts_grid(recs)


@axfn()
def callByName(func, args):
    fn = FUNCS.get(func) if isinstance(func, str) else func
    if fn is None:
        raise rt.UnknownFuncErr(str(func))
    if not isinstance(fn, rt.Fn) or not fn.native:
        raise Unsupported("callByName of an Axon-defined function (its parameter names)")
    a = need(args, Dict, "Dict")
    params = list(inspect.signature(fn.f).parameters.values())
    names = [p.name.rstrip("_") for p in params]
    for k in a.keys():
        if k not in names:
            raise Unsupported(f"callByName with argument {k!r} (Haxall's parameter names are not all reproduced)")
    vals = [a.get(n) for n in names]
    while vals and vals[-1] is None and params[len(vals) - 1].default is not inspect.Parameter.empty:
        vals.pop()
    return rt.call(fn, *vals)


_ = to_int


@axfn()
def params(fn):
    """AxonFuncsUtil.params: a grid of name and def (the default, evaluated)
    for an Axon function.  Core functions (their Fantom parameter names are
    not tracked) and defaults evaluated at call time are refused."""
    from baler.axon.lib.core import typed

    f = typed(fn, rt.Fn, "Fn")
    if f.native:
        raise Unsupported("params of a core function (its Fantom parameter names are not tracked)")
    rows = []
    for p in inspect.signature(f.f).parameters.values():
        if p.kind not in (p.POSITIONAL_ONLY, p.POSITIONAL_OR_KEYWORD):
            continue
        d = None if p.default is p.empty else p.default
        if d is rt.DEFAULT:
            raise Unsupported("params of a function whose default is evaluated at each call")
        # names.mangle appends one "_" to the names it changes; Axon names never start with "_"
        name = p.name.removesuffix("_")
        rows.append(Dict({"name": name, "def": d}))
    return Grid([rt.Col("name"), rt.Col("def")], rows)


@axfn()
def toAxonCode(val):
    """AxonFuncs.toAxonCode: haystack Etc.toAxon (see baler.axon.haystack_io.to_axon)."""
    from baler.axon.haystack_io import to_axon
    return to_axon(val)
