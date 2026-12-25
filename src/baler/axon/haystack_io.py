"""Zinc and Trio readers and Axon code for values: a port of Haxall 4.0.6's
src/core/haystack/fan/HaystackTokenizer.fan, ZincReader.fan,
TrioReader.fan, Etc.fan (toAxon, isTagName) and Kind.fan (valToAxon), with the parts of Fantom 1.0.83's DateTime.fromStr
(src/sys/java/fan/sys/DateTime.java) and InStream.readLine
(src/sys/java/fan/sys/InStream.java) they rely on.

    Copyright (c) 2009, 2010, SkyFoundry LLC
    Licensed under the Academic Free License version 3.0
    Fantom: Copyright (c) Brian Frank and Andy Frank; Academic Free License 3.0
    (see HAXALL_LICENSE beside this file; port by Baler, same licence terms
    for the ported parts)

Errors are Haxall's: sys::ParseErr (with Haxall's message), sys::ArgErr,
sys::Err, sys::CastErr.  Refused (Unsupported): values Baler's Axon has no
type for (XStr, the obsolete Bin), a DateTime whose offset is not its
zone's offset at that time (Fantom keeps such a value with fields and
instant that disagree), and fractions of a second below a microsecond.
"""

from __future__ import annotations

import datetime as dt
import re

from baler.axon import rt
from baler.axon.rt import (
    REMOVE,
    ArgErr,
    CastErr,
    Dict,
    Err,
    Grid,
    JMap,
    ParseErr,
    Unsupported,
)
from baler.axon.tokenizer import (
    _date,
    _time,
    fan_code,
    hex64,
    load_unit,
    normalize_uri,
    symbol_error,
)
from baler.axon.values import MARKER, NA, Number, Ref, Symbol, Uri

_EOF = "\0"


def _lower(c: str) -> bool:
    return "a" <= c <= "z"


def _upper(c: str) -> bool:
    return "A" <= c <= "Z"


def _alpha(c: str) -> bool:
    return _lower(c) or _upper(c)


def _digit(c: str) -> bool:
    return "0" <= c <= "9"


def _alnum(c: str) -> bool:
    return _alpha(c) or _digit(c)


def _space(c: str) -> bool:
    """Fantom Int.isSpace."""
    return c in " \t\n\r\f"


def _ref_char(c: str) -> bool:
    """haystack Ref.isIdChar."""
    return _alnum(c) or c in "_:-.~"


def ftrim(s: str) -> str:
    """Fantom Str.trim: chars <= ' ' at either end."""
    i, j = 0, len(s)
    while i < j and s[i] <= " ":
        i += 1
    while j > i and s[j - 1] <= " ":
        j -= 1
    return s[i:j]


def is_tag_name(n: str) -> bool:
    """haystack Etc.isTagName."""
    if not n:
        return False
    first = n[0]
    if not _lower(first):
        if first != "_" or len(n) == 1:
            return False
        if n[1] == "_":
            if len(n) < 4 or len(n) % 2 != 0:
                return False
            return all(i < 2 or c in "0123456789abcdefABCDEF" for i, c in enumerate(n))
    return all(_alnum(c) or c == "_" for c in n)


# --- Fantom DateTime.fromStr(s, checked=false) ---------------------------------------------------

_DAYS = (31, 28, 31, 30, 31, 30, 31, 31, 30, 31, 30, 31)


def _num(s: str, i: int) -> int:
    return ord(s[i]) - 48


def datetime_from_str(s: str):
    """DateTime.fromStr(s, false): None where Fantom gives null."""
    try:
        year = _num(s, 0) * 1000 + _num(s, 1) * 100 + _num(s, 2) * 10 + _num(s, 3)
        month = _num(s, 5) * 10 + _num(s, 6) - 1
        day = _num(s, 8) * 10 + _num(s, 9)
        hour = _num(s, 11) * 10 + _num(s, 12)
        mins = _num(s, 14) * 10 + _num(s, 15)
        sec = _num(s, 17) * 10 + _num(s, 18)
        if s[4] != "-" or s[7] != "-" or s[10] != "T" or s[13] != ":" or s[16] != ":":
            return None
        i, ns, tenth = 19, 0, 100000000
        if s[i] == ".":
            i += 1
            while True:
                c = s[i]
                if c < "0" or c > "9":
                    break
                ns += (ord(c) - 48) * tenth
                tenth //= 10
                i += 1
        offset = 0
        c = s[i]
        i += 1
        if c != "Z":
            off_hour = _num(s, i) * 10 + _num(s, i + 1)
            i += 2
            if s[i] != ":":
                return None
            i += 1
            off_min = _num(s, i) * 10 + _num(s, i + 1)
            i += 2
            offset = off_hour * 3600 + off_min * 60
            if c == "-":
                offset = -offset
            elif c != "+":
                return None
        if s[i] != " ":
            return None
        i += 1
        try:
            tz = rt.tz_name(s[i:])
        except ParseErr:
            return None
    except IndexError:  # Java's StringIndexOutOfBoundsException, caught the same way
        return None
    # the DateTime constructor's ArgErrs (also caught: null)
    if not (1901 <= year <= 2099) or not (0 <= month <= 11):
        return None
    leap = year % 4 == 0 and (year % 100 != 0 or year % 400 == 0)
    if day < 1 or day > _DAYS[month] + (1 if month == 1 and leap else 0):
        return None
    if not (0 <= hour <= 23 and 0 <= mins <= 59 and 0 <= sec <= 59 and 0 <= ns <= 999999999):
        return None
    if ns % 1000:
        raise Unsupported("a DateTime with fractions of a second below a microsecond")
    local = dt.datetime(year, month + 1, day, hour, mins, sec, ns // 1000)
    utc = (local - dt.timedelta(seconds=offset)).replace(tzinfo=dt.timezone.utc)
    v = rt.DateTime(utc, tz)
    if v.dt.replace(tzinfo=None) != local or v.dt.utcoffset() != dt.timedelta(seconds=offset):
        raise Unsupported(f"a DateTime whose offset is not its time zone's: {s}")
    return v


# --- HaystackTokenizer -------------------------------------------------------------------------------


class Tokenizer:
    """HaystackTokenizer: token kinds are the HaystackToken names (id, num,
    str, ref, symbol, uri, date, time, dateTime, nl, eof, and the operators'
    names: comma, colon, lbracket, ...)."""

    LITERALS = {"num", "str", "ref", "symbol", "uri", "date", "time", "dateTime"}
    DIS = {"id": "identifier", "keyword": "keyword", "num": "Number", "str": "Str", "ref": "Ref",
           "symbol": "Symbol", "uri": "Uri", "date": "Date", "time": "Time", "dateTime": "DateTime", "dot": ".",
           "colon": ":", "colon2": "::", "comma": ",", "semicolon": ";", "minus": "-", "eq": "==", "notEq": "!=",
           "lt": "<", "lt2": "<<", "ltEq": "<=", "gt": ">", "gt2": ">>", "gtEq": ">=", "lbrace": "{",
           "rbrace": "}", "lparen": "(", "rparen": ")", "lbracket": "[", "rbracket": "]", "arrow": "->",
           "fnArrow": "=>", "slash": "/", "assign": "=", "bang": "!", "question": "?", "amp": "&", "pipe": "|",
           "nl": "newline", "comment": "comment", "eof": "eof"}

    def __init__(self, src: str):
        self.src = src
        self.pos = 0
        self.tok = "eof"
        self.val = None
        self.line = 1
        self.cur = self.peek = _EOF
        self._consume()
        self._consume()

    def _consume(self):
        self.cur = self.peek
        if self.pos < len(self.src):
            self.peek = self.src[self.pos]
            self.pos += 1
        else:
            self.peek = _EOF

    def err(self, msg: str) -> ParseErr:
        self.val = msg
        return ParseErr(f"{msg} [line {self.line}]")

    def next(self) -> str:
        self.val = None
        while True:
            if self.cur in (" ", "\t", "\xa0"):
                self._consume()
                continue
            if self.cur == "/":
                if self.peek == "/":
                    self._skip_comment_sl()
                    continue
                if self.peek == "*":
                    self._skip_comment_ml()
                    continue
            break
        if self.cur in ("\n", "\r"):
            if self.cur == "\r" and self.peek == "\n":
                self._consume()
            self._consume()
            self.line += 1
            self.tok = "nl"
            return self.tok
        c, p = self.cur, self.peek
        if _alpha(c) or (c == "_" and (_alnum(p) or p == "_")):
            self.tok = self._id()
        elif c == '"':
            self.tok = self._str()
        elif c == "@":
            self.tok = self._ref()
        elif c == "^":
            self.tok = self._symbol()
        elif _digit(c):
            self.tok = self._num()
        elif c == "`":
            self.tok = self._uri()
        elif c == "-" and _digit(p):
            self.tok = self._num()
        else:
            self.tok = self._operator()
        return self.tok

    def _id(self) -> str:
        s = []
        while _alnum(self.cur) or self.cur == "_":
            s.append(self.cur)
            self._consume()
        self.val = "".join(s)
        return "id"

    def _num(self) -> str:
        if self.cur == "0" and self.peek == "x":
            self._consume()
            self._consume()
            s = []
            while True:
                if self.cur != _EOF and self.cur in "0123456789abcdefABCDEF":
                    s.append(self.cur)
                    self._consume()
                    continue
                if self.cur == "_":
                    self._consume()
                    continue
                break
            self.val = Number(float(hex64("".join(s))))
            return "num"
        s = [self.cur]
        self._consume()
        colons = dashes = unit_index = 0
        exp = False
        while True:
            c = self.cur
            if not _digit(c):
                if exp and c in "+-":
                    pass
                elif c == "-":
                    dashes += 1
                elif c == ":" and _digit(self.peek):
                    colons += 1
                elif (exp or colons >= 1) and c == "+":
                    pass
                elif c == ".":
                    if not _digit(self.peek):
                        break
                elif c in "eE" and (self.peek in "-+" or _digit(self.peek)) and self.peek != _EOF:
                    exp = True
                elif _alpha(c) or c in "%$/" or ord(c) > 128:
                    if unit_index == 0:
                        unit_index = len(s)
                elif c == "_":
                    if unit_index == 0 and _digit(self.peek):
                        self._consume()
                        continue
                    if unit_index == 0:
                        unit_index = len(s)
                else:
                    break
            s.append(c)
            self._consume()
        text = "".join(s)
        if dashes == 2 and colons == 0:
            self.val = _date(text)
            if self.val is None:
                raise self.err(f"Invalid Date literal '{text}'")
            return "date"
        if dashes == 0 and colons >= 1:
            if len(text) > 1 and text[1] == ":":
                text = "0" + text
            if colons == 1:
                text += ":00"
            self.val = _time(text)
            if self.val is None:
                raise self.err(f"Invalid Time literal '{text}'")
            return "time"
        if dashes >= 2:
            if self.cur != " " or not _upper(self.peek):
                if text.endswith("Z"):
                    text += " UTC"
                else:
                    raise self.err("Expecting timezone")
            else:
                self._consume()
                t = [text, " "]
                while _alnum(self.cur) or self.cur in "_-+":
                    t.append(self.cur)
                    self._consume()
                text = "".join(t)
            self.val = datetime_from_str(text)
            if self.val is None:
                raise self.err(f"Invalid DateTime literal '{text}'")
            return "dateTime"
        if unit_index == 0:
            f = _float(text)
            if f is None:
                raise self.err(f"Invalid Number literal '{text}'")
            self.val = Number(f)
        else:
            fs, us = text[:unit_index], text[unit_index:]
            f = _float(fs)
            if f is None:
                raise self.err(f"Invalid Number literal '{fs}'")
            unit = load_unit(us)
            if unit is None:
                raise self.err(f"Invalid unit name '{us}' [{fan_code(us, escape_unicode=True)}]")
            self.val = Number(f, unit)
        return "num"

    def _str(self) -> str:
        self._consume()
        triple = self.cur == '"' and self.peek == '"'
        if triple:
            self._consume()
            self._consume()
        s = []
        while True:
            ch = self.cur
            if ch == '"':
                self._consume()
                if triple:
                    if self.cur != '"' or self.peek != '"':
                        s.append('"')
                        continue
                    self._consume()
                    self._consume()
                break
            if ch == _EOF:
                raise self.err("Unexpected end of str")
            if ch == "\\":
                s.append(self._escape())
                continue
            self._consume()
            s.append(ch)
        self.val = "".join(s)
        return "str"

    def _id_chars(self) -> str:
        self._consume()
        s = []
        while _ref_char(self.cur):
            s.append(self.cur)
            self._consume()
        return "".join(s)

    def _ref(self) -> str:
        s = self._id_chars()
        if not s:
            raise self.err("Invalid empty Ref")
        self.val = Ref(s)
        return "ref"

    def _symbol(self) -> str:
        s = self._id_chars()
        if not s:
            raise self.err("Invalid empty Symbol")
        msg = symbol_error(s)
        if msg:
            raise ParseErr(msg)  # Symbol.fromStr (checked)
        self.val = Symbol(s)
        return "symbol"

    def _uri(self) -> str:
        self._consume()
        s = []
        while True:
            ch = self.cur
            if ch == "`":
                self._consume()
                break
            if ch == _EOF or ch == "\n":
                raise self.err("Unexpected end of uri")
            if ch == "\\":
                if self.peek in ":/?#[]@\\&=;" and self.peek != _EOF:
                    s.append(ch)
                    s.append(self.peek)
                    self._consume()
                    self._consume()
                else:
                    s.append(self._escape())
            else:
                self._consume()
                s.append(ch)
        self.val = Uri(normalize_uri("".join(s)))
        return "uri"

    def _escape(self) -> str:
        self._consume()
        simple = {"b": "\b", "f": "\f", "n": "\n", "r": "\r", "t": "\t", '"': '"', "$": "$", "'": "'", "`": "`",
                  "\\": "\\"}
        if self.cur in simple and self.cur != _EOF:
            c = simple[self.cur]
            self._consume()
            return c
        if self.cur == "u":
            self._consume()
            if self.cur == "{":
                self._consume()
                ch = n = 0
                while self.cur != "}":
                    if self.cur == _EOF or self.cur.lower() not in "0123456789abcdef":
                        raise self.err("Invalid hex value for \\u{x}")
                    ch = (ch << 4) | int(self.cur, 16)
                    n += 1
                    self._consume()
                if n == 0 or n > 6:
                    raise self.err("Invalid number of hex digits for \\u{x}")
                self._consume()
                if ch > 0x10FFFF or 0xD800 <= ch <= 0xDFFF:
                    raise Unsupported("a \\u{x} escape outside Unicode scalar values")
                return chr(ch)
            digits = ""
            for _ in range(4):
                digits += self.cur
                self._consume()
            if not re.fullmatch(r"[0-9a-fA-F]{4}", digits):
                raise self.err("Invalid hex value for \\uxxxx")
            ch = int(digits, 16)
            if 0xD800 <= ch <= 0xDFFF:
                raise Unsupported("a \\uxxxx surrogate escape")
            return chr(ch)
        raise self.err("Invalid escape sequence")

    _OPS1 = {",": "comma", ";": "semicolon", "[": "lbracket", "]": "rbracket", "{": "lbrace", "}": "rbrace",
             "(": "lparen", ")": "rparen", "/": "slash", ".": "dot", "?": "question", "&": "amp", "|": "pipe",
             _EOF: "eof"}

    def _operator(self) -> str:
        c = self.cur
        self._consume()
        if c in self._OPS1:
            return self._OPS1[c]
        two = {":": {":": "colon2"}, "<": {"<": "lt2", "=": "ltEq"}, ">": {">": "gt2", "=": "gtEq"},
               "-": {">": "arrow"}, "=": {"=": "eq", ">": "fnArrow"}, "!": {"=": "notEq"}}
        one = {":": "colon", "<": "lt", ">": "gt", "-": "minus", "=": "assign", "!": "bang"}
        if c in two:
            t = two[c].get(self.cur)
            if t is not None:
                self._consume()
                return t
            return one[c]
        raise self.err("Unexpected symbol: " + fan_code(c, "'") + " (0x" + format(ord(c), "x") + ")")

    def _skip_comment_sl(self):
        self._consume()
        self._consume()
        while self.cur not in ("\n", _EOF):
            self._consume()

    def _skip_comment_ml(self):
        self._consume()
        self._consume()
        depth = 1
        while True:
            if self.cur == "*" and self.peek == "/":
                self._consume()
                self._consume()
                depth -= 1
                if depth <= 0:
                    break
            if self.cur == "/" and self.peek == "*":
                self._consume()
                self._consume()
                depth += 1
                continue
            if self.cur == "\n":
                self.line += 1
            if self.cur == _EOF:
                break
            self._consume()


_FLOAT = re.compile(r"[+-]?(?:[0-9]+\.?[0-9]*|\.[0-9]+)(?:[eE][+-]?[0-9]+)?[fFdD]?")


def _float(s: str):
    """Float.fromStr(s, false) (Java's Double.parseDouble) for the strings
    the tokenizer can give: digits, '.', an exponent, '-'."""
    if not _FLOAT.fullmatch(s):
        if re.fullmatch(r"[-+]?(NaN|Infinity)|.*[xXpP].*", s):
            raise Unsupported(f"Float.fromStr of {s!r}")
        return None
    return float(s.rstrip("fFdD"))


# --- ZincReader ---------------------------------------------------------------------------------------


class ZincReader:
    def __init__(self, src: str | Tokenizer):
        self.tokenizer = src if isinstance(src, Tokenizer) else Tokenizer(src)
        self.ver = 3
        self.cur = self.peek = "eof"
        self.cur_val = self.peek_val = None
        self.cur_line = self.peek_line = 1
        self.consume()
        self.consume()

    def read_val(self):
        if self.cur == "id" and self.cur_val == "ver":
            val = self.parse_grid()
        else:
            val = self.parse_val()
        self.verify("eof")
        return val

    def read_grid(self) -> Grid:
        v = self.read_val()
        if not isinstance(v, Grid):
            raise CastErr(f"{rt.type_name(v)} cannot be cast to haystack::Grid")
        return v

    def parse_val(self):
        if self.cur == "id":
            ident = self.cur_val
            self.consume()
            if self.cur == "lparen":
                if self.peek == "num":
                    return self.parse_coord(ident)
                if not _upper(ident[0]):
                    raise self.err(f"Invalid XStr type {fan_code(ident)}")
                raise Unsupported(f"an XStr value ({ident})")
            kw = {"T": True, "F": False, "N": None, "M": MARKER, "NA": NA, "R": REMOVE,
                  "NaN": Number(float("nan")), "INF": Number(float("inf"))}
            if ident in kw:
                return kw[ident]
            raise self.err(f"Unexpected identifier {fan_code(ident)}")
        if self.cur in Tokenizer.LITERALS:
            return self.parse_literal()
        if self.cur == "minus" and self.peek_val == "INF":
            self.consume()
            self.consume()
            return Number(float("-inf"))
        if self.cur == "lbracket":
            return self.parse_list()
        if self.cur == "lbrace":
            return self.parse_dict(True)
        if self.cur == "lt2":
            return self.parse_grid()
        raise self.err(f"Unexpected token: {self.cur_to_str()}")

    def parse_coord(self, ident):
        from baler.axon.lib.misc import coord
        if ident != "C":
            raise self.err(f"Expecting 'C' for coord, not {fan_code(ident)}")
        self.consume("lparen")
        lat = self.consume_num()
        self.consume("comma")
        lng = self.consume_num()
        self.consume("rparen")
        return coord(Number(lat.val), Number(lng.val))  # Coord(lat.toFloat, lng.toFloat)

    def consume_num(self) -> Number:
        val = self.cur_val
        self.consume("num")
        return val

    def parse_literal(self):
        val = self.cur_val
        if self.cur == "ref" and self.peek == "str":
            val = Ref(val.id, self.peek_val)
            self.consume()
        self.consume()
        return val

    def parse_list(self):
        acc = []
        self.consume("lbracket")
        while self.cur not in ("rbracket", "eof"):
            acc.append(self.parse_val())
            if self.cur != "comma":
                break
            self.consume()
        self.consume("rbracket")
        return acc

    def parse_dict(self, allow_comma: bool):
        acc = JMap(ordered=allow_comma)
        braces = self.cur == "lbrace"
        if braces:
            self.consume("lbrace")
        while self.cur == "id":
            ident = self.cur_val
            if not _lower(ident[0]) and ident[0] != "_":
                raise self.err(f"Invalid dict tag name: {fan_code(ident)}")
            self.consume()
            val = MARKER
            if self.cur == "colon":
                self.consume()
                val = self.parse_val()
            acc.put(ident, val)
            if allow_comma and self.cur == "comma":
                self.consume()
        if braces:
            self.consume("rbrace")
        return acc.to_dict() if acc.m else rt.EMPTY

    def parse_grid(self) -> Grid:
        nested = self.cur == "lt2"
        if nested:
            self.consume("lt2")
            if self.cur == "nl":
                self.consume("nl")
        if self.cur != "id" or self.cur_val != "ver":
            raise self.err(f"Expecting grid 'ver' identifier, not {self.cur_to_str()}")
        self.consume()
        self.consume("colon")
        self.ver = self.check_version(self.consume_str())
        meta = rt.EMPTY
        if self.cur == "id":
            meta = self.parse_dict(False)
        self.consume("nl")
        cols = []
        while self.cur == "id":
            name = self.consume_tag_name()
            cmeta = rt.EMPTY
            if self.cur == "id":
                cmeta = self.parse_dict(False)
            if not is_tag_name(name):
                raise ArgErr(f"Invalid col name: {name} (must be valid tag name, see Etc.toTagName)")
            cols.append(rt.Col(name, cmeta))
            if self.cur != "comma":
                break
            self.consume("comma")
        if not cols:
            raise self.err("No columns defined")
        self.consume("nl")
        names = [c.name for c in cols]

        def finish_cols():
            seen = set()
            for n in names:
                if n in seen:
                    raise Err(f"Duplicate col name: {n}")
                seen.add(n)

        rows = []
        while True:
            if self.cur in ("nl", "eof") or (nested and self.cur == "gt2"):
                break
            cells = []
            for i in range(len(cols)):
                if self.cur in ("comma", "nl", "eof"):
                    cells.append(None)
                else:
                    cells.append(self.parse_val())
                if i + 1 < len(cols):
                    self.consume("comma")
            if not rows:
                finish_cols()  # GridBuilder.addRow
            rows.append(Dict(dict(zip(names, cells))))
            if (nested and self.cur == "gt2") or self.cur == "eof":
                break
            self.consume("nl")
        if self.cur == "nl":
            self.consume()
        if nested:
            self.consume("gt2")
        if not rows:
            finish_cols()  # GridBuilder.toGrid
        return Grid(cols, rows, meta)

    def check_version(self, s: str) -> int:
        if s == "3.0":
            return 3
        if s == "2.0":
            return 2
        raise self.err(f"Unsupported version {fan_code(s)}")

    def consume_tag_name(self) -> str:
        self.verify("id")
        ident = self.cur_val
        if not _lower(ident[0]) and ident[0] != "_":
            raise self.err(f"Invalid dict tag name: {fan_code(ident)}")
        self.consume()
        return ident

    def consume_str(self) -> str:
        val = self.cur_val
        self.consume("str")
        return val

    def verify(self, expected: str):
        if self.cur != expected:
            raise self.err(f"Expected {Tokenizer.DIS[expected]} not {self.cur_to_str()}")

    def cur_to_str(self) -> str:
        dis = Tokenizer.DIS[self.cur]
        if self.cur_val is None:
            return dis
        return f"{dis} {fan_code(rt.to_str(self.cur_val))}"

    def consume(self, expected: str | None = None):
        if expected is not None:
            self.verify(expected)
        self.cur, self.cur_val, self.cur_line = self.peek, self.peek_val, self.peek_line
        t = self.tokenizer
        self.peek = t.next()
        self.peek_val = t.val
        self.peek_line = t.line

    def err(self, msg: str) -> ParseErr:
        return ParseErr(f"{msg} [line {self.cur_line}]")


def read_zinc_grid(s: str) -> Grid:
    return ZincReader(s).read_grid()


# --- TrioReader ---------------------------------------------------------------------------------------


def read_lines(s: str) -> list:
    """Fantom InStream.readLine until null: lines end at \\n, \\r\\n or \\r."""
    out = re.split(r"\r\n|\r|\n", s)
    if out and out[-1] == "":
        out.pop()
    return out


class TrioReader:
    def __init__(self, s: str):
        self.lines = read_lines(s)
        self.pos = 0
        self.line_num = 0
        self.pushback = None
        self.name = None
        self.val = None

    def read_all_dicts(self) -> list:
        acc = []
        while True:
            rec = self.read_dict(False)
            if rec is None:
                return acc
            acc.append(rec)

    def read_dict(self, checked: bool = True):
        tags = JMap(ordered=True)
        r = self.read_tag()
        while r == 0:
            r = self.read_tag()
        if r == -1:
            if checked:
                raise Err("Expected dict not end of stream")
            return None
        tags.put(self.name, self.val)
        while True:
            r = self.read_tag()
            if r != 1:
                break
            if tags.m.get(self.name) is not None:
                raise self.err(f"Duplicate tag: {self.name}")
            tags.put(self.name, self.val)
        return tags.to_dict()

    def read_tag(self) -> int:
        line = self.read_line()
        while True:
            if line is None:
                return -1
            if line.startswith("-"):
                return 0
            if line == "" or line.startswith("//") or (_space(line[0]) and ftrim(line) == ""):
                line = self.read_line()
                continue
            break
        line_num = self.line_num
        colon = line.find(":")
        self.name = line
        self.val = MARKER
        if colon >= 0:
            self.name = ftrim(line[:colon])
            val_str = ftrim(line[colon + 1:])
            try:
                if val_str == "":
                    self.val = self.read_indented_text()
                else:
                    self.val = self.parse_scalar(val_str)
            except rt.AxonErr as e:
                raise self.err(f"Invalid tag value for {fan_code(self.name)}: {val_str}", line_num) from e
        if not is_tag_name(self.name):
            raise self.err(f"Invalid name: {self.name}", line_num)
        return 1

    def parse_scalar(self, s: str):
        ch = s[0]
        if _digit(ch) or ch == "-":
            if any(ord(c) > 0xFFFF for c in s):
                raise Unsupported("a Trio value with characters outside the BMP (Fantom sizes strings in UTF-16)")
            if len(s) == 17 and s[8] == "-":
                raise Err(f"Unsupported Ref format: {s}")
            if len(s) == 10 and s[4] == "-":
                d = _date(s)
                return s if d is None else d
            if len(s) > 20 and s[4] == "-":
                v = datetime_from_str(s + " UTC" if s.endswith("Z") else s)
                return s if v is None else v
            if len(s) > 3 and (s[1] == ":" or s[2] == ":"):
                sx = s
                if sx[1] == ":":
                    sx = "0" + sx
                if len(sx) == 5:
                    sx += ":00"
                t = _time(sx)
                return s if t is None else t
            if " " not in s:
                return self.read_as_zinc(s)
        elif ch in ('"', "`"):
            if s[-1] != s[0]:
                raise self.err(f"Invalid quoted literal: {s}")
            return self.read_as_zinc(s)
        elif ch in ("@", "^") or ch == "{" or s[-1] == ")":
            return self.read_as_zinc(s)
        elif ch == "[":
            if s == "[":
                return self.read_indented_list()
            return self.read_as_zinc(s)
        else:
            kw = {"true": True, "false": False, "T": True, "F": False, "NA": NA, "NaN": Number(float("nan")),
                  "INF": Number(float("inf")), "R": REMOVE}
            if s in kw:
                return kw[s]
            if s == "Zinc:":
                return self.read_as_zinc(self.read_indented_text())
            if s == "Trio:":
                return TrioReader(self.read_indented_text()).read_dict()
            if s.endswith(":"):
                raise Err(f"Unsupported indention format: {s}")
        return s

    @staticmethod
    def read_as_zinc(s: str):
        return ZincReader(s).read_val()

    def read_indented_text(self) -> str:
        min_indent = None
        lines = []
        while True:
            line = self.read_line()
            if line is None:
                break
            if len(line) > 1 and not _space(line[0]):
                self.pushback = line
                break
            lines.append(_trim_end(line))
            for i, c in enumerate(line):
                if not _space(c):
                    if min_indent is None or i < min_indent:
                        min_indent = i
                    break
        mi = min_indent if min_indent is not None else 2 ** 31 - 1
        buf = ""
        for x in lines:  # StrBuf.join(strip, "\n"): the separator only once the buffer is not empty
            buf += ("\n" if buf else "") + ("" if len(x) <= mi else x[mi:])
        return buf

    def read_indented_list(self):
        lines = [x for x in read_lines(self.read_indented_text()) if not ftrim(x).startswith("//")]
        return ZincReader("[" + "".join(x + " " for x in lines)).read_val()

    def read_line(self):
        if self.pushback is not None:
            s, self.pushback = self.pushback, None
            return s
        self.line_num += 1
        if self.pos >= len(self.lines):
            return None
        s = self.lines[self.pos]
        self.pos += 1
        return s

    def err(self, msg: str, line_num: int | None = None) -> ParseErr:
        return ParseErr(f"{msg} [Line {self.line_num if line_num is None else line_num}]")


def _trim_end(s: str) -> str:
    """Fantom Str.trimEnd: chars <= ' ' at the end."""
    j = len(s)
    while j > 0 and s[j - 1] <= " ":
        j -= 1
    return s[:j]


# --- Etc.toAxon (AxonFuncs.toAxonCode) ----------------------------------------------------------------


def to_axon(v) -> str:
    """haystack Etc.toAxon / Kind.valToAxon."""
    rt.check_refused(v)
    if v is None:
        return "null"
    if v is True:
        return "true"
    if v is False:
        return "false"
    if v is MARKER:
        return "marker()"
    if v is NA:
        return "na()"
    if v is REMOVE:
        return "none()"
    if isinstance(v, Number):
        f = v.val
        if f != f:
            return "nan()"
        if f == float("inf"):
            return "posInf()"
        if f == float("-inf"):
            return "negInf()"
        return rt.to_str(v)
    if isinstance(v, str):
        return fan_code(v)
    if isinstance(v, Ref):
        return "@" + v.id
    if isinstance(v, Symbol):
        return "^" + v.name
    if isinstance(v, Uri):
        return _uri_code(v.val)
    if isinstance(v, rt.DateTime):
        return f"parseDateTime({fan_code(v.to_str())})"
    if isinstance(v, (dt.date, rt.Time)) and not isinstance(v, dt.datetime):
        return rt.to_str(v)
    if isinstance(v, list):
        return "[" + ", ".join(to_axon(x) for x in v) + "]"
    from baler.axon.lib.misc import Coord, _u_str
    if isinstance(v, Coord):
        return f"coord({_u_str(v.ulat)},{_u_str(v.ulng)})"
    if isinstance(v, Dict):
        parts = []
        for n, x in v.items():
            s = n if is_tag_name(n) else fan_code(n)
            if x is not MARKER:
                s += ":" + to_axon(x)
            parts.append(s)
        return "{" + ", ".join(parts) + "}"
    if isinstance(v, Grid):
        raise rt.UnsupportedErr("Cannot format grid to Axon")
    if isinstance(v, rt.Span):
        return f"toSpan({fan_code(v.to_str())})"  # Span.toCode
    if isinstance(v, rt.DateSpan) and v.kind == "month":
        return rt.to_str(v.start)[:7]  # DateSpan.toCode: start.toLocale("YYYY-MM")
    # (other DateSpans: Haxall's period - day, week, range - is not always the one kept here)
    raise Unsupported(f"toAxonCode of {rt.type_name(v)}")


def _uri_code(s: str) -> str:
    """Fantom Uri.toCode."""
    esc = {"\n": "\\n", "\r": "\\r", "\f": "\\f", "\t": "\\t", "`": "\\`", "$": "\\$"}
    return "`" + "".join(esc.get(c, c) for c in s) + "`"
