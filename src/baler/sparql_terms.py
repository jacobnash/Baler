"""
The one place a value becomes SPARQL text. Every id, tag value, name, unit
or class that goes into a query or update goes through iri / iris / lit /
term / local here, never pasted into an f-string by hand:
tests/test_sparql_terms.py scans src/baler for SPARQL built any other way.

An IRI that can't sit between < and > is refused (SparqlTermError, a
ValueError), never mangled: a record id decoded from `~3E` would otherwise
end its IRI early and reach the rest of the graph. A literal is escaped as
SPARQL's STRING_LITERAL2 wants, whatever it holds.
"""

from __future__ import annotations

import ipaddress
import math
import re

_XSD = "http://www.w3.org/2001/XMLSchema#"
# SPARQL 1.1 IRIREF: anything but these may sit between < and >.
_IRIREF = re.compile(r'[^<>"{}|^`\\\x00-\x20]+')
_LANG = re.compile(r"[a-zA-Z]+(?:-[a-zA-Z0-9]+)*")
_BNODE = re.compile(r"[A-Za-z0-9_](?:[A-Za-z0-9_.-]*[A-Za-z0-9_-])?")
_LOCAL = re.compile(r"[A-Za-z_][A-Za-z0-9_-]*")
_ECHAR = {"\\": "\\\\", '"': '\\"', "\n": "\\n", "\r": "\\r", "\t": "\\t"}
# what a short "..." literal can't hold as is, and other control characters, which it can but
# which nobody reading a query should have to see raw
_ECHAR_RE = re.compile(r'[\\"\x00-\x1f\x7f]')
_SURROGATE = re.compile(r"[\ud800-\udfff]")


def _echar(m: re.Match) -> str:
    c = m.group()
    return _ECHAR.get(c) or f"\\u{ord(c):04X}"


class SparqlTermError(ValueError):
    """A value that can't be written into SPARQL as asked."""


try:  # Oxigraph checks an IRI against RFC 3987 and refuses the whole query for a bad one
    from pyoxigraph import NamedNode as _NamedNode
except ImportError:  # pragma: no cover - the scale profile's daemons without pyoxigraph
    _NamedNode = None  # type: ignore[assignment, misc]


_SCHEME_CHARS = frozenset("ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789+.-")
_BAD_PCT = re.compile(r"%(?![0-9A-Fa-f]{2})")
# C1 controls, surrogates, private use, and the non-characters: no ucschar holds them
_NOT_UCSCHAR = re.compile(
    "[\x7f-\x9f\ud800-\udfff\ue000-\uf8ff\ufdd0-\ufdef\ufffe\uffff"
    "\U000f0000-\U0010ffff]|[\U0001fffe\U0001ffff\U0002fffe\U0002ffff\U0003fffe\U0003ffff"
    "\U0004fffe\U0004ffff\U0005fffe\U0005ffff\U0006fffe\U0006ffff\U0007fffe\U0007ffff"
    "\U0008fffe\U0008ffff\U0009fffe\U0009ffff\U000afffe\U000affff\U000bfffe\U000bffff"
    "\U000cfffe\U000cffff\U000dfffe\U000dffff\U000efffe\U000effff]")


def scheme_end(text: str) -> int:
    """Where an IRI's scheme ends, just past its `:` (RFC 3986: a letter,
    then letters, digits, + . -), or 0 when `text` doesn't start with one.
    A scan up to the first `:`, not a pattern match: one pass, whatever
    the caller sends."""
    colon = text.find(":")
    if colon < 1 or not (text[0].isascii() and text[0].isalpha()):
        return 0
    return colon + 1 if all(c in _SCHEME_CHARS for c in text[1:colon]) else 0


def _rfc3987(uri: str) -> bool:
    """An approximation of RFC 3987's absolute IRI, for where Oxigraph's own
    check (pyoxigraph) isn't installed: a scheme, valid %HH escapes only, at
    most one #, [ ] only around an IP literal in the authority, and no code
    point that isn't a ucschar."""
    end = scheme_end(uri)
    if not end or _BAD_PCT.search(uri) or uri.count("#") > 1 or _NOT_UCSCHAR.search(uri):
        return False
    rest = uri[end:]
    if rest.startswith("//"):  # an authority: [userinfo@]host[:port], [ ] only around an IP literal
        authority = re.split(r"[/?#]", rest[2:], maxsplit=1)[0]
        userinfo, _, hostport = authority.rpartition("@")
        if any(c in userinfo for c in "@[]"):
            return False
        m6 = re.fullmatch(r"\[([^\[\]]*)\](?::[0-9]*)?", hostport)
        if m6:
            try:
                ipaddress.IPv6Address(m6.group(1))
            except ValueError:
                return False
        elif not re.fullmatch(r"[^:\[\]]*(?::[0-9]*)?", hostport):
            return False
        rest = rest[2 + len(authority):]
    return "[" not in rest and "]" not in rest


def is_iri(uri) -> bool:
    """Safe between < and > (SPARQL's IRIREF), and an IRI Oxigraph takes."""
    if not isinstance(uri, str) or not _IRIREF.fullmatch(uri):
        return False
    if _NamedNode is None:
        return _rfc3987(uri)
    try:
        _NamedNode(uri)
    except ValueError:
        return False
    return True


def iri(uri) -> str:
    """`<uri>`, or SparqlTermError if it isn't an IRIREF."""
    uri = str(uri) if uri is not None and not isinstance(uri, str) else uri
    if not is_iri(uri):
        raise SparqlTermError(f"not an IRI: {str(uri)[:80]!r}")
    return f"<{uri}>"


def iris(uris) -> str:
    """A VALUES list: each as iri()."""
    return " ".join(iri(u) for u in uris)


def local(name) -> str:
    """A prefixed name's local part (`brick:{local(c)}`): letters, digits, _ and -."""
    if not isinstance(name, str) or not _LOCAL.fullmatch(name):
        raise SparqlTermError(f"not a local name: {str(name)[:80]!r}")
    return name


def lit(value, datatype=None, lang=None) -> str:
    """A literal. Booleans and finite numbers as SPARQL's bare forms; anything
    else as an escaped string, with a language tag or a datatype IRI."""
    if datatype is None and lang is None:
        if isinstance(value, bool):
            return "true" if value else "false"
        if isinstance(value, int):
            return str(value)
        if isinstance(value, float):
            if math.isfinite(value):
                return repr(value)
            value, datatype = ("NaN" if math.isnan(value) else "INF" if value > 0 else "-INF"), _XSD + "double"
    value = str(value)
    if _SURROGATE.search(value):  # no UTF-8 for it: the store would fail the whole query
        raise SparqlTermError(f"not text: {value[:80]!r}")
    text = '"' + _ECHAR_RE.sub(_echar, value) + '"'
    if lang:
        if not isinstance(lang, str) or not _LANG.fullmatch(lang):
            raise SparqlTermError(f"not a language tag: {str(lang)[:40]!r}")
        return f"{text}@{lang}"
    if datatype is not None and str(datatype) != _XSD + "string":
        return f"{text}^^{iri(datatype)}"
    return text


def term(value) -> str:
    """An rdflib term (or a plain str, as a string literal) in SPARQL syntax."""
    from rdflib.term import BNode, Literal, URIRef

    if isinstance(value, URIRef):
        return iri(str(value))
    if isinstance(value, Literal):
        return lit(str(value), datatype=value.datatype, lang=value.language)
    if isinstance(value, BNode):  # a str too: it was written as a quoted literal, which no subject may be
        if not _BNODE.fullmatch(str(value)):
            raise SparqlTermError(f"not a blank node label: {str(value)[:80]!r}")
        return f"_:{value}"
    if isinstance(value, str):
        return lit(value)
    return iri(str(value))


def triples(ts) -> str:
    """The body of an INSERT DATA / DELETE DATA: each (s, p, o) as term()s."""
    return " ".join(f"{term(s)} {term(p)} {term(o)} ." for s, p, o in ts)


# A property path or class, token by token: a prefixed name, an <IRI>, `a`, or a path
# operator. No `.` `;` `,`, variables, keywords or literals: nothing that could add a
# triple pattern beside it or end the query's group.
_PATH_TOKEN = re.compile(r"\s*(?:(<[^<>]*>)|([A-Za-z][\w-]*)?:[A-Za-z_\d][\w-]*|a(?![\w:])|[|/^*+?()!])")


def fragment(text) -> str:
    """A class or property path a person wrote in SPARQL, e.g. a derivation's
    `brick:hasPart` or `(brick:feeds|^brick:isPartOf)+`, as it stands, if it
    is one; SparqlTermError otherwise."""
    if not isinstance(text, str) or not text.strip():
        raise SparqlTermError(f"not a SPARQL class or path: {str(text)[:80]!r}")
    i = 0
    while i < len(text.rstrip()):
        m = _PATH_TOKEN.match(text, i)
        if not m or (m.group(1) and not is_iri(m.group(1)[1:-1])):
            raise SparqlTermError(f"not a SPARQL class or path: {text[:80]!r}")
        i = m.end()
    return text


def rows(rs) -> str:
    """A multi-variable VALUES block's rows: each tuple's members as term()s."""
    return " ".join("(" + " ".join(term(v) for v in r) + ")" for r in rs)


def terms(values) -> str:
    """A one-variable VALUES list of rdflib terms (or plain strings, as literals)."""
    return " ".join(term(v) for v in values)


# One term exactly as iri() or lit() writes it (or as an older json.dumps-built literal did):
# for SPARQL text kept and written back later, e.g. an undo's saved triples.
_RENDERED_LIT = re.compile(
    r'"(?:[^"\\\n\r]|\\[tbnrf"\'\\]|\\u[0-9A-Fa-f]{4}|\\U[0-9A-Fa-f]{8})*"'
    r"(?:@[a-zA-Z]+(?:-[a-zA-Z0-9]+)*|\^\^<([^<>]*)>)?")


def rendered(text) -> str:
    """`text` if it is one SPARQL term as this module writes them, else SparqlTermError."""
    if isinstance(text, str):
        if text.startswith("<") and text.endswith(">") and is_iri(text[1:-1]):
            return text
        m = _RENDERED_LIT.fullmatch(text)
        if m and (m.group(1) is None or is_iri(m.group(1))):
            return text
    raise SparqlTermError(f"not a SPARQL term: {str(text)[:80]!r}")


def data(ts) -> str:
    """The body of an INSERT DATA / DELETE DATA from triples already written as terms (rendered())."""
    return " .\n".join(" ".join(rendered(t) for t in triple) for triple in ts) + " ."
