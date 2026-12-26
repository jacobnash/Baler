"""Axon tokenizer: a line-by-line port of Haxall 4.0.6's
src/core/axon/fan/parser/Tokenizer.fan and Token.fan.

    Copyright (c) 2009, SkyFoundry LLC
    Licensed under the Academic Free License version 3.0
    (see HAXALL_LICENSE beside this file; port by Baler, same licence terms
    for the ported parts)

Behaviour is kept as Haxall has it, including its quirks (line counting
skips newlines inside triple-quoted strings; a unit must be in the unit
database or start with "_").  Python-specific: tokens carry the line they
end on, values are baler.axon.values types.
"""

from __future__ import annotations

import datetime as dt
import re
from functools import lru_cache
from pathlib import Path

from baler.axon.values import DateSpan, Number, Ref, Symbol, Time, Uri

KEYWORDS = {"and", "catch", "defcomp", "deflinks", "do", "else", "end", "false", "if", "not", "null", "or",
            "return", "throw", "true", "try"}

# token kinds: "id", "typename", "val", "eof", a keyword's own text, or an operator's symbol
OPERATORS = {":", "::", ".", ";", ",", "+", "-", "*", "/", "!", "^", "?", "&", "=", "=>", "==", "!=", "<", "<=", ">",
             ">=", "<=>", "{", "}", "(", ")", "[", "]", "|", "_", "->", ".."}


class AxonSyntaxError(SyntaxError):
    """A syntax error with the 1-based line in the source."""

    def __init__(self, msg: str, line: int | None = None):
        super().__init__(f"{msg} [line {line}]" if line else msg)
        self.msg_text, self.line_no = msg, line


def _is_alpha(c: str) -> bool:
    return ("a" <= c <= "z") or ("A" <= c <= "Z")


def _is_digit(c: str) -> bool:
    return "0" <= c <= "9"


def _is_alnum(c: str) -> bool:
    return _is_alpha(c) or _is_digit(c)


def _is_id_char(c: str) -> bool:
    return _is_alnum(c) or c in "_:-.~"


_EOF = "\0"


_URI = re.compile(r"^(?:([A-Za-z][A-Za-z0-9+.\-]*):)?(?://([^/?#]*))?([^?#]*)(\?[^#]*)?(#.*)?$", re.DOTALL)
_DEFAULT_PORT = {"http": "80", "https": "443", "ftp": "21"}


def normalize_uri(u: str) -> str:
    """A uri literal as Fantom's Uri holds it (Haxall keeps Fantom Uris):
    scheme lower-cased, a default port dropped, an empty path after an
    authority becomes "/", and "." / ".." path segments resolved. Checked
    against haxall:side. A backslash is dropped before a char that no
    section of a uri escapes (Uri.java Parser.substring: delimEscMap has only
    : / ? # & ; = and the backslash itself); a uri still holding a backslash
    escape is otherwise left as written."""
    if "\\" in u:
        out, last = [], ""
        for ch in u:
            if last == "\\" and ch not in ":/?#&;=\\":
                out.pop()
            out.append(ch)
            last = "" if last == "\\" and ch == "\\" else ch
        u = "".join(out)
    m = _URI.match(u)
    if "\\" in u or not m:
        return u
    scheme, auth, path, query, frag = m.groups()
    if scheme:
        scheme = scheme.lower()
    if auth is not None and scheme in _DEFAULT_PORT and auth.endswith(":" + _DEFAULT_PORT[scheme]):
        auth = auth[: -len(_DEFAULT_PORT[scheme]) - 1]
    if auth is not None and path == "" and scheme in _DEFAULT_PORT:
        path = "/"
    if path not in (".", "..") and any(seg in (".", "..") for seg in path.split("/")):
        absolute = path.startswith("/")
        segs = path.strip("/").split("/") if path.strip("/") else []
        is_dir = path.endswith("/")
        out: list[str] = []
        for seg in segs:
            if seg == ".":
                is_dir = True
            elif seg == ".." and out and out[-1] != "..":
                out.pop()
                is_dir = True
            else:
                out.append(seg)
                is_dir = path.endswith("/")
        path = ("/" if absolute else "") + "/".join(out)
        if is_dir and out:
            path += "/"
    return (f"{scheme}:" if scheme else "") + (f"//{auth}" if auth is not None else "") + path + \
        (query or "") + (frag or "")


def _is_tag_char(c: str) -> bool:
    return c.isascii() and (c.isalnum() or c == "_")


def symbol_error(s: str) -> str | None:
    """Why `s` is not a valid symbol, as Haxall's haystack::Symbol.parse
    rejects it (a ParseErr there; a syntax error here), or None."""
    if not s:
        return "empty str"
    if not ("a" <= s[0] <= "z"):
        return f"invalid start char: {s}"
    colon = dot = dash = -1
    for i, c in enumerate(s):
        if c == ":":
            if colon >= 0:
                return f"too many colons: {s}"
            colon = i
        elif c == ".":
            if dot >= 0:
                return f"too many dots: {s}"
            dot = i
        elif c == "-":
            dash = i
        elif not _is_tag_char(c):
            return f"invalid char '{c}': {s}"
    if dot > 0:
        return f"compose symbols deprecated: {s}"
    if colon > 0:
        for part in (s[:colon], s[colon + 1 :]):
            if not part or not ("a" <= part[0] <= "z") or not _is_tag_char(part[-1]):
                return f"invalid name part: {s}"
        return None
    if dash > 0:
        for part in s.split("-"):
            if not part:
                return f"empty conjunct name: {s}"
            if not ("a" <= part[0] <= "z"):
                return f"invalid conjunct name: {s}"
    return None


@lru_cache(maxsize=1)
def _haxall_units() -> dict[str, str]:
    """Every unit name and symbol in Haxall 4.0.6's unit database -> the
    unit's symbol (its last name), as Number.loadUnit resolves it.

    haxall_units.txt is etc/sys/units.txt from the haxall:side (Haxall 4.0.6)
    image: the Fantom unit database (Copyright (c) Brian Frank and Andy Frank,
    and the Fantom contributors; Academic Free License 3.0). It differs from
    Baler's newer copy (baler/_data/units) in a few units - e.g. 4.0.6 has no
    BTU/lb_dry - and the parser follows 4.0.6 exactly."""
    out: dict[str, str] = {}
    path = Path(__file__).with_name("haxall_units.txt")
    for raw in path.read_text(encoding="utf-8").splitlines():
        line = raw.strip()
        if not line or line.startswith(("//", "--")):
            continue
        names = [n.strip() for n in line.split(";")[0].split(",") if n.strip()]
        for n in names:
            out.setdefault(n, names[-1])
    return out


def load_unit(s: str) -> str | None:
    """The unit symbol for a name or symbol in Haxall 4.0.6's unit database
    (Number.loadUnit: exact names only, no Baler aliases), or a custom
    `_unit` that Unit.define accepts (Unit.checkId: ASCII letters, `_`, `%`,
    `/`, `$` or chars above 128); None if unknown."""
    u = _haxall_units().get(s)
    if u is not None:
        return u
    if s.startswith("_") and all(c.isascii() and c.isalpha() or c in "_%/$" or ord(c) > 128 for c in s):
        return s
    return None


def hex64(digits: str) -> int:
    """Fantom Int.fromStr(s, 16) (FanInt.parseHex): r = (r << 4) | nibble in a
    64-bit long, so it wraps and "" is 0."""
    r = int(digits, 16) if digits else 0
    r &= (1 << 64) - 1
    return r - (1 << 64) if r >> 63 else r


def fan_code(s: str, q: str = '"', escape_unicode: bool = False) -> str:
    """Fantom Str.toCode(quote, escapeUnicode) (FanStr.java): Java chars, so
    a char above U+FFFF is two escaped surrogates."""
    out = [q]
    for c in s:
        if c == "\n":
            out.append("\\n")
        elif c == "\r":
            out.append("\\r")
        elif c == "\f":
            out.append("\\f")
        elif c == "\t":
            out.append("\\t")
        elif c == "\\":
            out.append("\\\\")
        elif c in "\"`'" and c == q:
            out.append("\\" + c)
        elif c == "$":
            out.append("\\$")
        elif c < " " or (escape_unicode and ord(c) > 127):
            units = [ord(c)] if ord(c) <= 0xFFFF else [0xD800 + ((ord(c) - 0x10000) >> 10),
                                                       0xDC00 + ((ord(c) - 0x10000) & 0x3FF)]
            out.extend("\\u{%x}" % u for u in units)
        else:
            out.append(c)
    return "".join(out) + q


def _date(s: str) -> dt.date | None:
    if not re.fullmatch(r"\d{4}-\d{2}-\d{2}", s):
        return None
    try:
        return dt.date.fromisoformat(s)
    except ValueError:
        return None


def _time(s: str) -> Time | None:
    # Fantom's Time.fromStr: any number of fraction digits, nanoseconds kept
    # (digits past the ninth are dropped)
    m = re.fullmatch(r"(\d{2}):(\d{2}):(\d{2})(?:\.(\d+))?", s)
    if not m:
        return None
    frac = (m.group(4) or "")[:9].ljust(9, "0")
    try:
        return Time(int(m.group(1)), int(m.group(2)), int(m.group(3)), int(frac))
    except ValueError:
        return None


def _float(s: str) -> float | None:
    if not re.fullmatch(r"[0-9]+(\.[0-9]+)?([eE][-+]?[0-9]+)?", s):
        return None
    return float(s)


class Tokenizer:
    def __init__(self, src: str, start_line: int = 0):
        self.src = src
        self.pos = 0
        self.start_line = start_line
        self.tok = "eof"
        self.val = None
        self.line = 1
        self.col = -2
        self.cur = _EOF
        self.peek = _EOF
        self._consume()
        self._consume()

    # -- chars --------------------------------------------------------------
    def _consume(self):
        if self.cur == "\n":
            self.col = 0
        else:
            self.col += 1
        self.cur = self.peek
        if self.pos < len(self.src):
            self.peek = self.src[self.pos]
            self.pos += 1
        else:
            self.peek = _EOF

    def err(self, msg: str) -> AxonSyntaxError:
        return AxonSyntaxError(msg, self.start_line + self.line)

    # -- tokens ------------------------------------------------------------------
    def next(self) -> str:
        self.val = None
        while True:
            if self.cur == "\n":
                self.line += 1
                self._consume()
                while self.cur == " ":
                    self._consume()
                continue
            if self.cur in (" ", "\t", " "):
                self._consume()
                continue
            if self.cur == "\r":
                raise self.err("Carriage return characters disallowed")
            if self.cur == "/":
                if self.peek == "/":
                    self._skip_comment_sl()
                    continue
                if self.peek == "*":
                    self._skip_comment_ml()
                    continue
            break
        c = self.cur
        if c == "r" and self.peek == '"':
            self.tok = self._raw_str()
        elif _is_alpha(c):
            self.tok = self._word()
        elif c == '"':
            self.tok = self._str()
        elif c == "@":
            self.tok = self._ref()
        elif _is_digit(c):
            self.tok = self._num()
        elif c == "^":
            self.tok = self._symbol()
        elif c == "`":
            self.tok = self._uri()
        else:
            self.tok = self._operator()
        return self.tok

    def _word(self) -> str:
        s = []
        while _is_alnum(self.cur) or self.cur == "_":
            s.append(self.cur)
            self._consume()
        ident = "".join(s)
        self.val = ident
        if ident[0].isupper():
            return "typename"
        if ident in KEYWORDS:
            self.val = None
            return ident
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
            return "val"
        s = [self.cur]
        self._consume()
        colons = dashes = unit_index = 0
        exp = False
        while True:
            c = self.cur
            if not _is_digit(c):
                if exp and c in "+-":
                    pass
                elif c == "-":
                    dashes += 1
                elif c == ":" and _is_digit(self.peek):
                    colons += 1
                elif (exp or colons >= 1) and c == "+":
                    pass
                elif c == ".":
                    if not _is_digit(self.peek):
                        break
                elif c in "eE" and (self.peek in "-+" or _is_digit(self.peek)) and self.peek != _EOF:
                    exp = True
                elif _is_alpha(c) or c in "%$" or (c != _EOF and ord(c) > 128) or (c == "/" and self.peek != "/"):
                    if unit_index == 0:
                        unit_index = len(s)
                elif c == "_":
                    if unit_index == 0 and _is_digit(self.peek):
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
            d = _date(text)
            if d is None:
                raise self.err(f"Invalid date literal '{text}'")
            self.val = d
            return "val"
        if dashes == 1 and colons == 0:
            start = _date(text + "-01")
            if start is not None:
                self.val = DateSpan.month(start.year, start.month)
                return "val"
        if dashes == 0 and colons >= 1:
            if len(text) > 1 and text[1] == ":":
                text = "0" + text
            if colons == 1:
                text += ":00"
            t = _time(text)
            if t is None:
                raise self.err(f"Invalid time literal '{text}'")
            self.val = t
            return "val"
        if unit_index == 0:
            f = _float(text)
            if f is None:
                raise self.err(f"Invalid number literal '{text}'")
            self.val = Number(f)
        else:
            f = _float(text[:unit_index])
            if f is None:
                raise self.err(f"Invalid number literal '{text}'")
            us = text[unit_index:]
            unit = load_unit(us)
            if unit is None:
                raise self.err(f"Invalid unit name '{us}' [{fan_code(us, escape_unicode=True)}]")
            self.val = Number(f, unit)
        return "val"

    def _raw_str(self) -> str:
        self._consume()
        self._consume()
        s = []
        while True:
            ch = self.cur
            if ch == '"':
                self._consume()
                break
            if ch == _EOF or ch == "\n":
                raise self.err("Unexpected end of str")
            self._consume()
            s.append(ch)
        self.val = "".join(s)
        return "val"

    def _str(self) -> str:
        self._consume()
        if self.cur == '"' and self.peek == '"':
            return self._str_triple()
        s = []
        while True:
            ch = self.cur
            if ch == '"':
                self._consume()
                break
            if ch == "$":
                raise self.err("String interpolation not supported (use \\$ to escape)")
            if ch == _EOF or ch == "\n":
                raise self.err("Unexpected end of str")
            if ch == "\\":
                s.append(self._escape())
                continue
            self._consume()
            s.append(ch)
        self.val = "".join(s)
        return "val"

    def _str_triple(self) -> str:
        self._consume()
        self._consume()
        s = []
        start_col = self.col
        while True:
            ch = self.cur
            if ch == "$":
                raise self.err("String interpolation not supported (use \\$ to escape)")
            if ch == _EOF:
                raise self.err("Unexpected end of str")
            if ch == "\\":
                s.append(self._escape())
                continue
            if ch == '"':
                if self.col < start_col:
                    raise self.err(f"Leading space in multi-line string must be {start_col}")
                self._consume()
                if self.cur == '"' and self.peek == '"':
                    self._consume()
                    self._consume()
                    break
            if self.col >= start_col:
                if ch != '"':
                    self._consume()
                s.append(ch)
            elif ch == "\n":
                self._consume()
                s.append(ch)
            else:
                if ch != " ":
                    raise self.err(f"Leading space in multi-line string must be {start_col}")
                self._consume()
        self.val = "".join(s)
        return "val"

    def _id_chars(self, what: str) -> str:
        self._consume()
        s = []
        while _is_id_char(self.cur):
            s.append(self.cur)
            self._consume()
        if not s:
            raise self.err(f"Invalid empty {what}")
        return "".join(s)

    def _ref(self) -> str:
        self.val = Ref(self._id_chars("ref"))
        return "val"

    def _symbol(self) -> str:
        text = self._id_chars("symbol")
        msg = symbol_error(text)
        if msg:
            raise self.err(msg)
        self.val = Symbol(text)
        return "val"

    def _uri(self) -> str:
        self._consume()
        s = []
        while True:
            ch = self.cur
            if ch == "`":
                self._consume()
                break
            if ch == "$":
                raise self.err("String interpolation not supported (use \\$ to escape)")
            if ch == _EOF or ch == "\n":
                raise self.err("Unexpected end of uri")
            if ch == "\\":
                if self.peek in ":/?#[]@\\&=;$":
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
        return "val"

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
                ch, n = 0, 0
                while self.cur != "}":
                    if self.cur == _EOF or self.cur.lower() not in "0123456789abcdef":
                        raise self.err("Invalid hex value for \\u{x}")
                    ch = (ch << 4) | int(self.cur, 16)
                    n += 1
                    self._consume()
                if n == 0 or n > 6:
                    raise self.err("Invalid number of hex digits for \\u{x}")
                self._consume()
                return chr(ch)
            digits = ""
            for _ in range(4):
                digits += self.cur
                self._consume()
            if not re.fullmatch(r"[0-9a-fA-F]{4}", digits):
                raise self.err("Invalid hex value for \\uxxxx")
            return chr(int(digits, 16))
        raise self.err("Invalid escape sequence")

    def _operator(self) -> str:
        c = self.cur
        self._consume()
        cur = self.cur
        if c == _EOF:
            return "eof"
        if c == "\r":
            raise self.err("Carriage return \\r not allowed in source")
        two = {("!", "="): "!=", ("-", ">"): "->", (".", "."): "..", (":", ":"): "::", (">", "="): ">=",
               ("=", "="): "==", ("=", ">"): "=>"}
        if (c, cur) in two:
            self._consume()
            return two[(c, cur)]
        if c == "<":
            if cur == "=":
                self._consume()
                if self.cur == ">":
                    self._consume()
                    return "<=>"
                return "<="
            return "<"
        if c in "!&()*+,-./:;=>?[]{|}^_":
            return c
        raise self.err(f"Unexpected symbol: {c} (0x{ord(c):x})")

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


def tokenize(src: str) -> list[tuple[str, object]]:
    """[(kind, val)] up to (not including) eof - for tests."""
    t = Tokenizer(src)
    out = []
    while t.next() != "eof":
        out.append((t.tok, t.val))
    return out
