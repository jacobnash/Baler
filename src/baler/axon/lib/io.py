"""Axon's io* functions on in-memory handles: strings and byte buffers.

A port of Haxall 4.0.6's src/ext/hxIO/fan/IOFuncs.fan and IOHandle.fan
(StrHandle, BufHandle, SkipHandle), the Fantom 1.0.83 sys InStream/
StrInStream line and string reading they use (InStream.java,
StrInStream.java), haystack TrioWriter.fan, and util JsonOutStream.fan's
string escaping.  Copyright (c) SkyFoundry LLC,
Brian Frank and Andy Frank; Academic Free License 3.0 (see
../HAXALL_LICENSE).

Handles are a Str (read as text, written by appending), a Buf (bytes, read
as UTF-8) or an ioSkip of one of those.  Files, records, http/ftp, zip and
gzip handles are not reproduced (Baler code has no project file system):
they raise rt.Unsupported, as do inputs whose bytes are not valid UTF-8 and
JSON options that depend on the server's settings.
"""

from __future__ import annotations

import base64
import binascii
import hashlib
import hmac as _hmac
import os
import zlib

from baler.axon import rt
from baler.axon.lib import axfn
from baler.axon.lib.core import Stream, need, num, to_int
from baler.axon.rt import Dict, Grid, Number, Unsupported, type_name
from baler.axon.values import MARKER, Ref, Uri


class Buf:
    """A Fantom in-memory Buf (as Buf.random, fromBase64 and toDigest make
    them: positioned at 0)."""

    __slots__ = ("data",)

    def __init__(self, data: bytes):
        self.data = bytes(data)

    def __repr__(self):
        return f"Buf({len(self.data)} bytes)"


class Handle:
    """An IOHandle value (ioFromBase64, ioSkip)."""

    def __init__(self, kind: str, src, opts: Dict | None = None):
        self.kind, self.src, self.opts = kind, src, opts

    def __repr__(self):
        return f"IOHandle({self.kind})"


class _In:
    """An InStream over text (Str.in) or over bytes decoded as UTF-8."""

    def __init__(self, text: str | None = None, data: bytes | None = None):
        self.text, self.data, self.pos = text, data, 0
        self.pushback: list[int] = []

    def read(self) -> int | None:
        if self.text is not None:
            raise Unsupported("binary read on Str.in (an UnsupportedErr)")
        if self.pushback:
            raise Unsupported("a byte read after a pushed back char")
        if self.pos >= len(self.data):
            return None
        self.pos += 1
        return self.data[self.pos - 1]

    def r_char(self) -> int:
        if self.pushback:
            return self.pushback.pop()
        if self.text is not None:
            if self.pos >= len(self.text):
                return -1
            self.pos += 1
            return ord(self.text[self.pos - 1])
        d = self.data
        if self.pos >= len(d):
            return -1
        b = d[self.pos]
        n = 1 if b < 0x80 else 2 if 0xC0 <= b < 0xE0 else 3 if 0xE0 <= b < 0xF0 else 0
        if n == 0 or self.pos + n > len(d):
            raise Unsupported("bytes that are not UTF-8 (Fantom's decoder is not reproduced for them)")
        try:
            ch = d[self.pos:self.pos + n].decode("utf-8")
        except UnicodeDecodeError:
            raise Unsupported("bytes that are not UTF-8 (Fantom's decoder is not reproduced for them)") from None
        self.pos += n
        return ord(ch)

    def unread_char(self, c: int):
        self.pushback.append(c)

    def read_line(self, max_: int | None = None) -> str | None:
        limit = None
        if max_ is not None:
            if max_ == 0:
                return ""
            if max_ < 0:
                raise rt.ArgErr(f"Invalid max: {max_}")
            limit = max_
        c = self.r_char()
        if c < 0:
            return None
        buf: list[str] = []
        while True:
            if c == 0x0A:
                break
            if c == 0x0D:
                c = self.r_char()
                if c >= 0 and c != 0x0A:
                    self.unread_char(c)
                break
            if c > 0xFFFF and limit is not None:
                raise Unsupported("a line limit on text outside the BMP (UTF-16 lengths)")
            buf.append(chr(c))
            if limit is not None and len(buf) >= limit:
                break
            c = self.r_char()
            if c < 0:
                break
        return "".join(buf)

    def read_all_str(self) -> str:
        out: list[str] = []
        last = -1
        while True:
            c = self.r_char()
            if c < 0:
                break
            if c == 0x0D:
                out.append("\n")
            elif not (last == 0x0D and c == 0x0A):
                out.append(chr(c))
            last = c
        return "".join(out)

    def read_all_lines(self) -> list[str]:
        out = []
        while True:
            ln = self.read_line()
            if ln is None:
                return out
            out.append(ln)


def _handle(h):
    if isinstance(h, (str, Buf, Handle)):
        return h
    if isinstance(h, (Uri, Dict)):
        raise Unsupported("file, record and network I/O handles (Baler code has no project file system)")
    raise rt.ArgErr(f"Cannot obtain IO handle from {type_name(h) if h is not None else 'null'}")


def _open_in(h) -> _In:
    h = _handle(h)
    if isinstance(h, str):
        return _In(text=h)
    if isinstance(h, Buf):
        return _In(data=h.data)
    if h.kind == "buf":
        return _In(data=h.src.data)
    if h.kind == "skip":
        inp = _open_in(h.src)
        opts = h.opts
        if opts.has("bom"):
            raise Unsupported("ioSkip bom (charset switching)")
        if opts.has("bytes"):
            for _ in range(_opt_int(opts, "bytes")):
                inp.read()
        if opts.has("chars"):
            for _ in range(_opt_int(opts, "chars")):
                c = inp.r_char()
                if c > 0xFFFF:
                    raise Unsupported("skipping chars outside the BMP (UTF-16 units)")
        if opts.has("lines"):
            for _ in range(_opt_int(opts, "lines")):
                inp.read_line()
        return inp
    raise Unsupported(f"I/O handle {h.kind}")


def _opt_int(opts: Dict, name: str) -> int:
    v = opts.get(name)
    return to_int(need(v, Number, "Number"))


def _in_to_bytes(h) -> bytes:
    h = _handle(h)
    if isinstance(h, str):
        return rt_bmp_utf8(h)
    if isinstance(h, Buf):
        return h.data
    if h.kind == "buf":
        return h.src.data
    raise Unsupported(f"reading the bytes of an {h.kind} handle")


def rt_bmp_utf8(s: str) -> bytes:
    """Str.toBuf: UTF-8 (Java encodes an unpaired surrogate as '?')."""
    try:
        return s.encode("utf-8")
    except UnicodeEncodeError:
        raise Unsupported("text with unpaired surrogates") from None


def _write_str(h, text: str):
    """withOut on a Str handle: the handle's text with `text` appended."""
    h = _handle(h)
    if isinstance(h, str):
        return h + text
    raise Unsupported("writing to a non-Str I/O handle")


# --- functions -----------------------------------------------------------------------------------


@axfn()
def ioRandom(size):
    return Buf(os.urandom(max(0, to_int(size))))


@axfn()
def ioReadStr(handle):
    return _open_in(handle).read_all_str()


@axfn()
def ioWriteStr(str_, handle):
    return _write_str(handle, need(str_, str, "Str"))


@axfn()
def ioReadLines(handle, opts=None):
    inp = _open_in(handle)
    if opts is not None and need(opts, Dict, "Dict").has("limit"):
        mx = to_int(need(opts.get("limit"), Number, "Number"))
        out = []
        while True:
            ln = inp.read_line(mx)
            if ln is None:
                return out
            out.append(ln)
    return inp.read_all_lines()


@axfn()
def ioEachLine(handle, fn):
    inp = _open_in(handle)
    n = 0
    while True:
        ln = inp.read_line()
        if ln is None:
            return num(n)
        rt.call(fn, ln, num(n))
        n += 1


@axfn()
def ioStreamLines(handle):
    _handle(handle)

    def lines():
        inp = _open_in(handle)
        while True:
            ln = inp.read_line()
            if ln is None:
                return
            yield ln

    return Stream(lines)


@axfn()
def ioWriteLines(lines, handle):
    return _write_str(handle, "".join(need(x, str, "Str") + "\n" for x in need(lines, list, "List")))


@axfn()
def ioFromBase64(s):
    s = need(s, str, "Str")
    if not s.isascii():
        raise Unsupported("base64 text with non-ASCII characters")
    try:
        data = base64.b64decode(s + "=" * (-len(s) % 4), altchars=None, validate=True)
    except (binascii.Error, ValueError):
        raise Unsupported("base64 text Python and Fantom may decode differently") from None
    return Handle("buf", Buf(data))


@axfn()
def ioToBase64(handle, opts=None):
    data = _in_to_bytes(handle)
    if opts is not None and need(opts, Dict, "Dict").has("uri"):
        return base64.urlsafe_b64encode(data).decode("ascii").rstrip("=")
    return base64.b64encode(data).decode("ascii")


@axfn()
def ioToHex(handle):
    return _in_to_bytes(handle).hex()


@axfn()
def ioCrc(handle, algorithm):
    alg = need(algorithm, str, "Str")
    data = _in_to_bytes(handle)
    if alg == "CRC-32":
        return Number(float(zlib.crc32(data)))
    if alg == "CRC-32-Adler":
        return Number(float(zlib.adler32(data)))
    raise Unsupported(f"ioCrc algorithm {alg!r}")


_DIGESTS = {"MD5": "md5", "SHA-1": "sha1", "SHA1": "sha1", "SHA-256": "sha256", "SHA-384": "sha384",
            "SHA-512": "sha512"}


def _digest(alg) -> str:
    a = _DIGESTS.get(need(alg, str, "Str"))
    if a is None:
        raise Unsupported(f"digest algorithm {alg!r}")
    return a


@axfn()
def ioDigest(handle, algorithm):
    return Buf(hashlib.new(_digest(algorithm), _in_to_bytes(handle)).digest())


@axfn()
def ioHmac(handle, algorithm, key):
    return Buf(_hmac.new(_in_to_bytes(key), _in_to_bytes(handle), _digest(algorithm)).digest())


@axfn()
def ioPbk(algorithm, password, salt, iterations, keyLen):
    alg = need(algorithm, str, "Str")
    h = {"PBKDF2WithHmacSHA1": "sha1", "PBKDF2WithHmacSHA256": "sha256", "PBKDF2WithHmacSHA512": "sha512"}.get(alg)
    if h is None:
        raise Unsupported(f"ioPbk algorithm {alg!r}")
    pw = need(password, str, "Str")
    if not pw.isascii():
        raise Unsupported("ioPbk with a non-ASCII password (Java's PBEKeySpec encoding)")
    n, k = to_int(iterations), to_int(keyLen)
    if n < 1 or k < 1:
        raise Unsupported("ioPbk with a non-positive iteration count or key length")
    return Buf(hashlib.pbkdf2_hmac(h, pw.encode("ascii"), _in_to_bytes(salt), n, k))


@axfn()
def ioSkip(handle, opts):
    return Handle("skip", _handle(handle), need(opts, Dict, "Dict"))


# --- writers -------------------------------------------------------------------------------------


@axfn()
def ioWriteJson(val, handle, opts=None):
    if opts is not None and not need(opts, Dict, "Dict").is_empty():
        raise Unsupported("ioWriteJson options (resolved through the server's json filetype settings)")
    if not isinstance(val, str):
        raise Unsupported(f"ioWriteJson of a {type_name(val)} (only Str is reproduced)")
    return _write_str(handle, _json_str(val))


def _json_str(s: str) -> str:
    out = ['"']
    for ch in s:
        c = ord(ch)
        if c > 0xFFFF:
            raise Unsupported("JSON text outside the BMP (written as UTF-16 escapes)")
        if c <= 0x7F:
            esc = {0x08: "\\b", 0x0C: "\\f", 0x0A: "\\n", 0x0D: "\\r", 0x09: "\\t", 0x5C: "\\\\", 0x22: '\\"'}
            if c in esc:
                out.append(esc[c])
            elif c < 0x20:
                out.append(f"\\u{c:04x}")
            else:
                out.append(ch)
        else:
            out.append(f"\\u{c:04x}")
    out.append('"')
    return "".join(out)


_TRIO_KEYWORDS = {"true", "false", "T", "F", "INF", "NA", "NaN", "R", "Zinc"}


def _trio_quote(s: str) -> bool:
    if not s:
        return True
    if ord(s[0]) > 127:
        return False
    if not (s[0].isascii() and s[0].isalpha()):
        return True
    if s in _TRIO_KEYWORDS:
        return True
    for ch in s:
        c = ord(ch)
        if c == 127:
            raise Unsupported("DEL in a trio string (an index error in TrioWriter)")
        if c < 127 and not (ch.isascii() and (ch.isalnum() or ch in " -_")):
            return True
    return False


def _split_lines(s: str) -> list[str]:
    """Fantom Str.splitLines: \\n, \\r\\n or \\r."""
    out, cur, i = [], [], 0
    while i < len(s):
        c = s[i]
        if c == "\n" or c == "\r":
            out.append("".join(cur))
            cur = []
            if c == "\r" and i + 1 < len(s) and s[i + 1] == "\n":
                i += 1
        else:
            cur.append(c)
        i += 1
    out.append("".join(cur))
    return out


def _utf16_key(s: str):
    return s.encode("utf-16-be")


def _trio_dict(d: Dict, no_sort: bool) -> str:
    names = list(d.keys())
    if not no_sort:
        names.sort(key=_utf16_key)
        for n in ("dis", "name", "id"):
            if n in names:
                names.remove(n)
                names.insert(0, n)
        if "src" in names:
            names.remove("src")
            names.append("src")
    out = []
    for n in names:
        v = d.get(n)
        if v is None:
            continue
        if v is MARKER:
            out.append(n + "\n")
            continue
        out.append(n + ":")
        if isinstance(v, str):
            if "\n" not in v:
                if any(ord(c) < 0x20 or ord(c) == 0x7F for c in v):
                    raise Unsupported("a trio string with control characters (Str.toCode)")
                out.append((rt.to_zinc(v) if _trio_quote(v) else v) + "\n")
            else:
                out.append("\n")
                out.extend("  " + ln + "\n" for ln in _split_lines(v))
        elif isinstance(v, bool):
            out.append(("true" if v else "false") + "\n")
        elif isinstance(v, Ref):
            raise Unsupported("a Ref in trio (Kind.valToZinc)")
        elif isinstance(v, Grid) or (isinstance(v, (list, Dict)) and _has_grid(v)):
            raise Unsupported("nested grids in trio")
        else:
            out.append(rt.to_zinc(v) + "\n")
    return "".join(out)


def _has_grid(v) -> bool:
    if isinstance(v, Grid):
        return True
    if isinstance(v, list):
        return any(_has_grid(x) for x in v)
    if isinstance(v, Dict):
        return any(_has_grid(x) for _, x in v.items())
    return False


@axfn()
def ioWriteTrio(val, handle, opts=None):
    from baler.axon.lib.data import to_recs

    no_sort = opts is not None and need(opts, Dict, "Dict").has("noSort")
    dicts = to_recs(val)
    text = "---\n".join(_trio_dict(d, no_sort) for d in dicts)
    return _write_str(handle, text)


# --- Zinc and Trio (IOFuncs.ioReadZinc/ioReadTrio: haystack ZincReader/TrioReader, see haystack_io) -----


def _read_raw(handle) -> str:
    """The handle's chars as the readers' InStream gives them (no newline
    normalisation)."""
    inp = _open_in(handle)
    out = []
    while True:
        c = inp.r_char()
        if c < 0:
            return "".join(out)
        out.append(chr(c))


@axfn()
def ioReadZinc(handle):
    from baler.axon.haystack_io import read_zinc_grid
    return read_zinc_grid(_read_raw(handle))


@axfn()
def ioReadTrio(handle):
    from baler.axon.haystack_io import TrioReader
    return TrioReader(_read_raw(handle)).read_all_dicts()
