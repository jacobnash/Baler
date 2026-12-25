"""Axon's uri functions and the Uri `+` operator.

A port of Fantom 1.0.83's sys Uri.java (the Decoder, Encoder, normalize,
plus, name/basename/ext) and Haxall 4.0.6's AxonFuncs uri functions and
Operators.fan Add.evalUri.  Copyright (c) Brian Frank and Andy Frank,
SkyFoundry LLC; Academic Free License 3.0 (see ../HAXALL_LICENSE).

NEVER WRONG: characters outside the Basic Multilingual Plane (Java chars
are UTF-16 units) and a port number that is not a Java int raise
rt.Unsupported.
"""

from __future__ import annotations

from baler.axon import rt
from baler.axon.lib import axfn
from baler.axon.lib.core import bmp, need
from baler.axon.rt import Number, ParseErr, Unsupported
from baler.axon.values import Uri

SCHEME, USER, HOST, PATH, QUERY, FRAG = 0x01, 0x02, 0x04, 0x08, 0x10, 0x20

_CHAR = [0] * 128
_DELIM_ESC = [0] * 128


def _init():
    unreserved = SCHEME | USER | HOST | PATH | QUERY | FRAG
    for rng in (("a", "z"), ("A", "Z"), ("0", "9")):
        for i in range(ord(rng[0]), ord(rng[1]) + 1):
            _CHAR[i] = unreserved
    for c in "-._~":
        _CHAR[ord(c)] = unreserved
    for c in "!$&'()*,;=":
        _CHAR[ord(c)] = USER | HOST | PATH | QUERY | FRAG
    _CHAR[ord("+")] = SCHEME | USER | HOST | PATH | FRAG
    _CHAR[ord(":")] = HOST | PATH | USER | QUERY | FRAG
    _CHAR[ord("/")] = PATH | QUERY | FRAG
    _CHAR[ord("?")] = QUERY | FRAG
    _CHAR[ord("#")] = 0
    _CHAR[ord("[")] = HOST
    _CHAR[ord("]")] = HOST
    _CHAR[ord("@")] = PATH | QUERY | FRAG
    for c, m in ((":", PATH), ("/", PATH), ("?", PATH), ("#", PATH | QUERY), ("&", QUERY), (";", QUERY),
                 ("=", QUERY), ("\\", SCHEME | USER | HOST | PATH | QUERY | FRAG)):
        _DELIM_ESC[ord(c)] = m


_init()


class _Err(Exception):
    pass


class FUri:
    """A parsed Fantom Uri (the Sections fields)."""

    def __init__(self):
        self.scheme = self.host = self.user_info = self.port = self.path_str = self.query_str = self.frag = None
        self.path: list[str] | None = None

    # --- Sections.normalize ---
    def normalize(self):
        if self.scheme in ("http", "https", "ftp"):
            p = {"http": 80, "https": 443, "ftp": 21}[self.scheme]
            if self.port is not None and self.port == p:
                self.port = None
            if not self.path_str:
                self.path_str = "/"
                if self.path is None:
                    self.path = []
        if self.path is None:
            return
        is_abs = self.path_str.startswith("/")
        is_dir = self.path_str.endswith("/")
        dot_last = modified = False
        path = list(self.path)
        i = 0
        while i < len(path):
            seg = path[i]
            if seg == "." and (len(path) > 1 or self.host is not None):
                del path[i]
                modified = dot_last = True
                i -= 1
            elif seg == ".." and i > 0 and path[i - 1] != "..":
                del path[i]
                del path[i - 1]
                modified = True
                i -= 2
                dot_last = True
            else:
                dot_last = False
            i += 1
        if modified:
            if dot_last:
                is_dir = True
            if not path or path[-1] == "..":
                is_dir = False
            self.path = path
            self.path_str = _path_str(is_abs, path, is_dir)

    def to_str(self) -> str:
        out = []
        if self.scheme is not None:
            out.append(self.scheme + ":")
        if self.user_info is not None or self.host is not None or self.port is not None:
            out.append("//")
            if self.user_info is not None:
                out.append(self.user_info + "@")
            if self.host is not None:
                out.append(self.host)
            if self.port is not None:
                out.append(":" + str(self.port))
        if self.path_str is not None:
            out.append(self.path_str)
        if self.query_str is not None:
            out.append("?" + self.query_str)
        if self.frag is not None:
            out.append("#" + self.frag)
        return "".join(out)

    def encode(self) -> str:
        out: list[str] = []
        if self.scheme is not None:
            out.append(self.scheme + ":")
        if self.user_info is not None or self.host is not None or self.port is not None:
            out.append("//")
            if self.user_info is not None:
                _encode(out, self.user_info, USER)
                out.append("@")
            if self.host is not None:
                _encode(out, self.host, HOST)
            if self.port is not None:
                out.append(":" + str(self.port))
        if self.path_str is not None:
            _encode(out, self.path_str, PATH)
        if self.query_str is not None:
            out.append("?")
            _encode(out, self.query_str, QUERY)
        if self.frag is not None:
            out.append("#")
            _encode(out, self.frag, FRAG)
        return "".join(out)

    def is_path_abs(self) -> bool:
        return bool(self.path_str) and self.path_str.startswith("/")

    def is_dir(self) -> bool:
        return bool(self.path_str) and self.path_str.endswith("/")

    def name(self) -> str:
        return self.path[-1] if self.path else ""


def _path_str(is_abs: bool, path: list[str], is_dir: bool) -> str:
    s = ("/" if is_abs else "") + "/".join(path)
    if is_dir and not (s and s[-1] == "/"):
        s += "/"
    return s


def _encode(out: list[str], s: str, section: int):
    c = 0
    for ch in s:
        prev = c
        c = ord(ch)
        if c < 128 and (_CHAR[c] & section) and prev != 0x5C:
            out.append(ch)
            continue
        if c == 0x5C and prev != 0x5C:
            continue
        if c == 0x20 and section == QUERY:
            out.append("+")
        else:
            for b in ch.encode("utf-8"):
                out.append(f"%{b:02X}")
        if c == 0x5C:
            c = 0


def _hex(c: str) -> int:
    if "0" <= c <= "9":
        return ord(c) - 48
    if "a" <= c <= "f":
        return ord(c) - 87
    if "A" <= c <= "F":
        return ord(c) - 55
    raise _Err("Invalid hex char")


class _Decoder:
    def __init__(self, s: str, decoding: bool):
        self.s = bmp(s)
        self.decoding = decoding
        self.dpos = 0
        self.escaped = False

    def decode(self) -> FUri:
        s, u = self.s, FUri()
        n = len(s)
        pos = 0
        has_upper = False
        for i, ch in enumerate(s):
            c = ord(ch)
            if c < 128 and _CHAR[c] & SCHEME:
                has_upper |= "A" <= ch <= "Z"
                continue
            if ch != ":":
                break
            pos = i + 1
            u.scheme = s[:i].lower() if has_upper else s[:i]
            break
        if pos + 1 < n and s[pos] == "/" and s[pos + 1] == "/":
            auth_start, auth_end, at, colon = pos + 2, n, -1, -1
            for i in range(auth_start, n):
                c = s[i]
                if c in "/?#":
                    auth_end = i
                    break
                if c == "@" and at < 0:
                    at, colon = i, -1
                elif c == ":":
                    colon = i
                elif c == "]":
                    colon = -1
            host_start, host_end = auth_start, auth_end
            if at > 0:
                u.user_info = self.sub(auth_start, at, USER)
                host_start = at + 1
            if colon > 0:
                txt = s[colon + 1:auth_end]
                try:
                    port = int(txt, 10)
                except ValueError:
                    raise _Err("port") from None
                if not txt.lstrip("+-").isdigit() or not -(2**31) <= port < 2**31:
                    raise Unsupported(f"uri port {txt!r} (Java Integer.parseInt)")
                u.port = port
                host_end = colon
            u.host = self.sub(host_start, host_end, HOST)
            pos = auth_end
        path_start, path_end, num_segs, prev = pos, n, 1, 0
        for i in range(path_start, n):
            c = s[i]
            if prev != "\\":
                if c in "?#":
                    path_end = i
                    break
                if i != path_start and c == "/":
                    num_segs += 1
                prev = c
            else:
                prev = c if c != "\\" else 0
        u.path_str = self.sub(path_start, path_end, PATH)
        u.path = _segments(u.path_str)
        pos = path_end
        if pos < n and s[pos] == "?":
            q_start, q_end, prev = pos + 1, n, 0
            for i in range(q_start, n):
                c = s[i]
                if prev != "\\":
                    if c == "#":
                        q_end = i
                        break
                    prev = c
                else:
                    prev = c if c != "\\" else 0
            u.query_str = self.sub(q_start, q_end, QUERY)
            pos = q_end
        if pos < n and s[pos] == "#":
            u.frag = self.sub(pos + 1, n, FRAG)
        u.normalize()
        return u

    def sub(self, start: int, end: int, section: int) -> str:
        s = self.s
        buf: list[str] = []
        if not self.decoding:
            last = ""
            for i in range(start, end):
                ch = s[i]
                if last == "\\" and ord(ch) < 128 and (_DELIM_ESC[ord(ch)] & section) == 0:
                    buf.pop()
                buf.append(ch)
                last = "" if (last == "\\" and ch == "\\") else ch
            return "".join(buf)
        self.dpos = start
        while self.dpos < end:
            c = self.next_char(section)
            if self.escaped and c < 128 and (_DELIM_ESC[c] & section):
                buf.append("\\")
            buf.append(chr(c))
        return "".join(buf)

    def next_char(self, section: int) -> int:
        c = self.next_octet(section)
        k = c >> 4
        if k <= 7:
            return c
        if k in (12, 13):
            c2 = self.next_octet(section)
            if (c2 & 0xC0) != 0x80:
                raise _Err("Invalid UTF-8 encoding")
            return ((c & 0x1F) << 6) | (c2 & 0x3F)
        if k == 14:
            c2 = self.next_octet(section)
            c3 = self.next_octet(section)
            if (c2 & 0xC0) != 0x80 or (c3 & 0xC0) != 0x80:
                raise _Err("Invalid UTF-8 encoding")
            v = ((c & 0x0F) << 12) | ((c2 & 0x3F) << 6) | (c3 & 0x3F)
            if 0xD800 <= v <= 0xDFFF:
                raise Unsupported("a decoded UTF-16 surrogate")
            return v
        raise _Err("Invalid UTF-8 encoding")

    def next_octet(self, section: int) -> int:
        s = self.s
        if self.dpos >= len(s):
            raise _Err("end")
        ch = s[self.dpos]
        self.dpos += 1
        if ch == "%":
            self.escaped = True
            if self.dpos + 2 > len(s):
                raise _Err("end")
            v = (_hex(s[self.dpos]) << 4) | _hex(s[self.dpos + 1])
            self.dpos += 2
            return v
        self.escaped = False
        c = ord(ch)
        if ch == "+" and section == QUERY:
            return 0x20
        if c >= 128 or (_CHAR[c] & section) == 0:
            raise _Err("Invalid char")
        return c


def _segments(p: str) -> list[str]:
    n = len(p)
    if n == 0 or p == "/":
        return []
    if p[-1] == "/" and not (n >= 2 and p[-2] == "\\"):
        n -= 1
    out: list[str] = []
    seg_start, prev = 0, ""
    for i, c in enumerate(p):
        if prev != "\\":
            if c == "/":
                if i > 0:
                    out.append(p[seg_start:i])
                seg_start = i + 1
            prev = c
        else:
            prev = c if c != "\\" else ""
    if seg_start < n:
        out.append(p[seg_start:])
    return out


def parse(s: str, decoding: bool = False, checked: bool = True) -> FUri | None:
    try:
        return _Decoder(s, decoding).decode()
    except (_Err, IndexError):
        if not checked:
            return None
        raise ParseErr(f"Invalid Uri: {s!r}") from None


def of(u) -> FUri:
    return parse(need(u, Uri, "Uri").val)


def to_uri(f: FUri) -> Uri:
    return Uri(f.to_str())


def plus(base: FUri, r: FUri) -> FUri:
    """Uri.plus: RFC 3986 5.2.2 as Fantom implements it."""
    if r.scheme is not None:
        return r
    if r.host is not None and base.scheme is None:
        return r
    if r.is_path_abs() and base.host is None:
        return r
    t = FUri()
    if r.host is not None:
        t.user_info, t.host, t.port = r.user_info, r.host, r.port
        t.path_str, t.path = r.path_str, r.path
        t.query_str = r.query_str
    else:
        if not r.path_str:
            t.path_str, t.path = base.path_str, base.path
            t.query_str = r.query_str if r.query_str is not None else base.query_str
        else:
            if r.path_str.startswith("/"):
                t.path_str, t.path = r.path_str, r.path
            else:
                _merge(t, base, r)
            t.query_str = r.query_str
        t.user_info, t.host, t.port = base.user_info, base.host, base.port
    t.scheme = base.scheme
    t.frag = r.frag
    t.normalize()
    return t


def _merge(t: FUri, base: FUri, r: FUri):
    base_abs, base_dir, r_dir = base.is_path_abs(), base.is_dir(), r.is_dir()
    dot_last = False
    if not base.path:
        tp = list(r.path)
    else:
        tp = list(base.path)
        if not base_dir:
            tp.pop()
        for seg in r.path:
            if seg == ".":
                dot_last = True
                continue
            if seg == "..":
                if tp:
                    tp.pop()
                    dot_last = True
                    continue
                if base_abs:
                    continue
            tp.append(seg)
            dot_last = False
    t.path = tp
    t.path_str = _path_str(base_abs, tp, r_dir or dot_last)


def add(a: Uri, b):
    """Operators.fan Add.evalUri."""
    if isinstance(b, str):
        r = parse(b, checked=False)
        if r is None:
            raise rt.EvalErr(f"Invalid Uri: {b!r}")
    elif isinstance(b, Uri):
        r = of(b)
    else:
        raise rt.EvalErr(f"Unsupported operation: Uri + {rt.type_name(b)}")
    return to_uri(plus(of(a), r))


# --- functions -----------------------------------------------------------------------------------


@axfn()
def parseUri(val, checked=True):
    f = parse(need(val, str, "Str"), checked=rt.truth(checked))
    return None if f is None else to_uri(f)


@axfn()
def uriDecode(val, checked=True):
    f = parse(need(val, str, "Str"), decoding=True, checked=rt.truth(checked))
    if f is None:
        # declared to return a non-nullable Uri: Fantom's coercion of the null fails
        raise rt.NullErr("Coerce to non-null")
    return to_uri(f)


@axfn()
def uriEncode(val):
    return of(val).encode()


@axfn()
def uriName(val):
    return of(val).name()


@axfn()
def uriPath(val):
    return list(of(val).path)


@axfn()
def uriBasename(val):
    n = of(val).name()
    dot = n.rfind(".")
    if dot < 2:
        if dot < 0 or n in (".", ".."):
            return n
    return n[:dot]


@axfn()
def uriExt(val):
    n = of(val).name()
    dot = n.rfind(".")
    if dot < 2:
        if dot < 0 or n in (".", ".."):
            return None
    return n[dot + 1:]


@axfn()
def uriScheme(val):
    return of(val).scheme


@axfn()
def uriHost(val):
    return of(val).host


@axfn()
def uriPort(val):
    p = of(val).port
    return None if p is None else Number(float(p))


@axfn()
def uriIsDir(val):
    return of(val).is_dir()


@axfn()
def uriPathStr(val):
    return of(val).path_str



@axfn()
def uriFrag(val):
    return of(val).frag


@axfn()
def uriQueryStr(val):
    return of(val).query_str

