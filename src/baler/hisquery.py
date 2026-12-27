"""
Axon-style `readAll(filter).hisRead(span)` queries over Baler's own
two stores - the thing a SkySpark user reaches for first when they want
to see what a piece of equipment is doing ("read(ahu and air).hisRead(
thisMonth)" and every point's history is on screen). Served by
ingest_api.py's `GET /his`, rendered by ui/his.html.

Three separate concerns, three separate steps, so each is testable
without live services:

  1. parse_query()   - Axon-shaped text -> Query (mode, filter AST, span
                        text, optional rollup). Grammar in the docstring
                        of Parser below.
  2. compile_filter() - Haystack filter AST -> one SPARQL SELECT over the
                        entity graph. A name matches three ways at once:
                        as a Haystack marker (haystack:hasTag, see
                        ingest._write_tags); as a Brick class - with every
                        subclass and Brick alias folded in, case-insensitive,
                        so `Temperature_Sensor`, `AHU`, `air_handling_unit`
                        all work; and as a Brick *tag word* - the words a
                        class name is made of (brick:hasAssociatedTag), so
                        `temperature and sensor` finds Brick-typed points
                        that never had a Haystack tag. Brick's own hierarchy
                        comes from the vendored ontology via brick_vocab.py
                        (see that module for why); whatever the live graph
                        adds on top - a Brick extension in its own namespace,
                        mapping.py's PROJ classes - comes from the graph
                        itself (GraphVocab below), so an extension class is
                        found under its Brick parent, by its own name, by
                        its aliases, and by the tag words it declares.
  3. resolve_span()  - Axon DateSpan vocabulary (today, thisMonth,
                        2026-09, 2026-09-01..2026-09-07, ...) -> a
                        half-open [start, end) pair of aware datetimes in
                        a given IANA timezone.

The only deliberate departure from Axon: hisRead here accepts EQUIPMENT
matches, not just points, and expands them to every point they
brick:hasPoint (through owl:sameAs merges, same as ingest.points_of_equip).
In Axon, `read(ahu).hisRead(today)` is an error (an equip rec has no
history); here it's the whole reason to have the feature - "show me this
AHU" shouldn't require the user to know the equipRef syntax first.

Tag paths follow refs: `equipRef->ahu`, `equipRef->siteRef->dis == "HQ"`.
A hop follows the graph edge when there is one (equipRef is
brick:isPointOf) and the raw Haystack ref tag otherwise.

Comparisons follow Haystack's rules (checked against haxall's own
FilterTest cases, tests/test_haxall_filter_vectors.py): never true on a
missing tag, never across kinds (a Str vs a Number), and Numbers only with
an identical unit - `temp > 72°F` doesn't match a unitless 72, and there's
no unit conversion. Date and time literals, `^symbol` terms and
`ts->date` / `ts->time` on DateTimes work too.

Not Axon, and not pretending to be: no arithmetic, no functions beyond
hisRead/hisRollup. Those produce an explicit parse error naming what isn't
supported, never a silent wrong answer.
"""

from __future__ import annotations

import bisect
import json
import os
import re
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
from functools import lru_cache
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from opentelemetry import context as otel_context

from baler import brick_vocab, tracing
from baler import sparql_terms as sq
from baler._paths import data_path

tracer = tracing.get_tracer(__name__)

DEFAULT_SPAN = "today"

# Axon's hisRead applies a default row limit too (10,000 in SkySpark, with
# `{-limit}` to lift it) - this keeps a month of 5-second data from
# turning one browser request into a 500k-row JSON body by accident.
DEFAULT_LIMIT = 10_000
# Values a /his response may carry in total, raw or rolled up (#33); a
# request can ask for another budget, or 0 for none.
DEFAULT_MAX_SAMPLES = 200_000
# Series a /his response carries at most (Baler#244): readAll(equip) at 100k
# points was 42 MB and 15 s, 63% of it describing points. Pages follow in
# point-id order (run_query's `after`); 0 turns the bound off.
DEFAULT_SERIES_LIMIT = int(os.environ.get("BALER_HIS_SERIES_LIMIT") or "1000")

# Auto-downsampling (run_query's max_samples, the chart page's /his): the
# bucket widths it picks from, and the narrowest worth folding - below this
# raw samples are already about that dense.
_AUTO_STEPS = [10, 15, 30, 60, 120, 300, 600, 900, 1800, 3600, 7200, 21600, 43200, 86400]
_AUTO_MIN_PER_SERIES = 100


def auto_interval(span_seconds: float, n_series: int, max_samples: int) -> int | None:
    """Bucket width (s) that keeps n_series under max_samples total for the
    span, or None when raw samples would fit at that density anyway."""
    if n_series <= 0 or span_seconds <= 0:
        return None
    per_series = max(_AUTO_MIN_PER_SERIES, max_samples // n_series)
    want = span_seconds / per_series
    if want < _AUTO_STEPS[0]:
        return None
    return next((s for s in _AUTO_STEPS if s >= want), _AUTO_STEPS[-1])
MAX_LIMIT = 200_000

FOLDS = ("avg", "min", "max", "sum", "count")

# Axon duration unit suffixes -> seconds, or None for calendar units that
# have no fixed length (handled by date_trunc in timeseries.read_rollup).
_UNIT_SECONDS = {
    "s": 1, "sec": 1,
    "min": 60,
    "h": 3600, "hr": 3600,
    "day": 86400,
    "wk": 7 * 86400,
    "mo": None,
    "yr": None,
}


class HisQueryError(ValueError):
    """Anything wrong with the query text itself - surfaces as a 400."""


class NoMatchError(HisQueryError):
    """`read(filter)` (singular) matched nothing - Axon's UnknownRecErr.
    Surfaces as a 404; a readAll that matches nothing is just empty."""


_REF_ID = re.compile(r"[A-Za-z0-9_:~./,\-]+")


def ref(id_) -> str:
    """A record id as a Haystack filter ref term (`@id`), for building a filter around it:
    f"siteRef=={hisquery.ref(site)}". The id is refused unless every character is one a ref token holds;
    pasted as is, an id like `x or point` ended the ref and widened the filter to every point."""
    text = str(getattr(id_, "id", id_))
    text = text.removeprefix("@")
    if not _REF_ID.fullmatch(text):
        raise HisQueryError(f"not a record id: {text!r}")
    return "@" + text


# --- tokenizer ---------------------------------------------------------

_TOKEN_RE = re.compile(
    r"""
      (?P<DATETIME>\d{4}-\d{2}-\d{2}T\d{2}:\d{2}(?::\d{2}(?:\.\d+)?)?(?:Z|[+-]\d{2}:\d{2})(?:[ ]+[A-Z][A-Za-z0-9_+\-/]*)?)
    | (?P<DATE>\d{4}-\d{2}-\d{2})
    | (?P<MONTH>\d{4}-\d{2})(?![\d-])
    | (?P<TIME>\d{1,2}:\d{2}(?::\d{2}(?:\.\d+)?)?)
    | (?P<NUMBER>-?\d+(?:\.\d+)?(?:[eE][+-]?\d+)?)(?P<UNIT>[A-Za-z°%$£€_/\u0080-\uffff][A-Za-z0-9°%$£€_/\u0080-\uffff]*)?
    | (?P<SYMBOL>\^[A-Za-z_][A-Za-z0-9_:\-]*)
    | (?P<SPEC>[a-z][A-Za-z0-9_]*(?:\.[a-z][A-Za-z0-9_]*)*::[A-Z][A-Za-z0-9_]*)
    | (?P<STRING>"(?:[^"\\]|\\.)*")
    | (?P<URI>`(?:[^`\\]|\\.)*`)
    | (?P<REF>@[A-Za-z0-9_:~./,\-]+)
    | (?P<RANGE>\.\.)
    | (?P<ARROW>->)
    | (?P<OP>==|!=|<=|>=|<|>)
    | (?P<PUNCT>[().,])
    | (?P<NAME>[A-Za-z_][A-Za-z0-9_]*)
    | (?P<COMMENT>//[^\n]*)
    | (?P<WS>\s+)
    """,
    re.VERBOSE,
)

KEYWORDS = {"and", "or", "not", "true", "false", "null"}


@dataclass
class Token:
    kind: str
    value: str
    pos: int
    unit: str | None = None


def tokenize(source: str) -> list[Token]:
    tokens: list[Token] = []
    i = 0
    while i < len(source):
        m = _TOKEN_RE.match(source, i)
        if m is None:
            raise HisQueryError(f"unexpected character {source[i]!r} at position {i}")
        i = m.end()
        kind = m.lastgroup
        if kind in ("WS", "COMMENT"):
            continue
        if kind == "UNIT":
            # NUMBER's optional unit suffix - lastgroup reports the last
            # group that matched, so fold it back into a NUMBER token.
            tokens.append(Token("NUMBER", m.group("NUMBER"), m.start(), unit=m.group("UNIT")))
            continue
        value = m.group()
        if kind == "NAME" and value in KEYWORDS:
            kind = value
        tokens.append(Token(kind or "?", value, m.start()))
    tokens.append(Token("EOF", "", len(source)))
    return tokens


# --- filter AST ----------------------------------------------------------


@dataclass(frozen=True)
class Ref:
    id: str


@dataclass(frozen=True)
class Num:
    """A Number literal: `72`, `72°F`. Haystack compares numbers only when
    their units are identical (no conversion)."""

    val: float
    unit: str | None = None


@dataclass(frozen=True)
class DateTimeLit:
    """`2020-09-01T01:00:00-04:00 New_York`: compares by instant; `==` also
    needs the same Haystack timezone where the value has one stored."""

    iso: str  # with offset (Z kept as +00:00)
    tz: str | None


@dataclass(frozen=True)
class UriLit:
    """A Uri literal: `http://example.com/`. Compares only with Uri values."""

    text: str


@dataclass(frozen=True)
class DateLit:
    text: str  # YYYY-MM-DD


@dataclass(frozen=True)
class TimeLit:
    text: str  # hh:mm:ss[.fff]


@dataclass(frozen=True)
class Has:
    name: str


@dataclass(frozen=True)
class Cmp:
    name: str
    op: str
    value: object  # str | float | int | bool | Ref


@dataclass(frozen=True)
class Path:
    """`equipRef->siteRef->dis == "HQ"`: follow each ref tag in `hops`,
    then test `leaf` (a Has or Cmp) on the entity at the end."""

    hops: tuple[str, ...]
    leaf: object


@dataclass(frozen=True)
class Spec:
    """`ph::Ahu`, `ph.points::ZoneAirTempSensor`: a Xeto spec."""

    qname: str


@dataclass(frozen=True)
class Not:
    node: object


@dataclass(frozen=True)
class And:
    left: object
    right: object


@dataclass(frozen=True)
class Or:
    left: object
    right: object


@dataclass
class Rollup:
    fold: str
    interval: str  # as written, e.g. "1hr" - see parse_interval


@dataclass
class Query:
    mode: str  # "read" (first match only) or "readAll"
    filter: object
    filter_text: str
    span_text: str | None  # None -> DEFAULT_SPAN
    rollup: Rollup | None
    source: str
    # after the read, in order: ("sort", tag) ("sortr", tag) ("first",)
    # ("hisClip", span text or None) ("hisInterpolate",)  - Baler#18
    post: tuple = ()


# --- parser --------------------------------------------------------------


class Parser:
    """
    query    := source ("." call)*
    source   := ("read" | "readAll") "(" filter ")"
              | filter                        # bare filter = readAll
    call     := "hisRead" "(" spanText ")"
              | "hisRollup" "(" fold "," interval ")"
              | "hisClip" "(" [spanText] ")" | "hisInterpolate" "(" ")"
              | ("sort" | "sortr") "(" [string] ")" | "first" "(" ")"
    filter   := condOr
    condOr   := condAnd ("or" condAnd)*
    condAnd  := term ("and" term)*
    term     := "(" filter ")" | "not" term | name cmpOp value | name
    value    := string | number | bool | ref
    """

    def __init__(self, source: str):
        self.source = source
        self.tokens = tokenize(source)
        self.i = 0

    def _peek(self, offset: int = 0) -> Token:
        j = min(self.i + offset, len(self.tokens) - 1)
        return self.tokens[j]

    def _advance(self) -> Token:
        tok = self.tokens[self.i]
        if tok.kind != "EOF":
            self.i += 1
        return tok

    def _at(self, kind: str, value: str | None = None) -> bool:
        tok = self._peek()
        return tok.kind == kind and (value is None or tok.value == value)

    def _expect(self, kind: str, value: str | None = None) -> Token:
        tok = self._peek()
        if not self._at(kind, value):
            want = value or kind.lower()
            got = tok.value or "end of input"
            raise HisQueryError(f"expected {want!r} but found {got!r} at position {tok.pos}")
        return self._advance()

    def parse(self) -> Query:
        mode = "readAll"
        if self._at("NAME") and self._peek().value in ("read", "readAll") and self._peek(1).kind == "PUNCT" and self._peek(1).value == "(":
            mode = self._advance().value
            self._expect("PUNCT", "(")
            start = self._peek().pos
            node = self._parse_filter()
            end_tok = self._expect("PUNCT", ")")
            filter_text = self.source[start:end_tok.pos].strip()
        else:
            start = self._peek().pos
            node = self._parse_filter()
            filter_text = self.source[start:self._peek().pos].strip()

        span_text = None
        rollup = None
        post: list[tuple] = []
        while self._at("PUNCT", "."):
            self._advance()
            fn = self._expect("NAME")
            if fn.value == "hisRead":
                if span_text is not None:
                    raise HisQueryError("hisRead may only appear once")
                span_text = self._span_arg("hisRead")
                if not span_text:
                    raise HisQueryError("hisRead() needs a span, e.g. hisRead(today) or hisRead(2026-09)")
            elif fn.value == "hisClip":
                post.append(("hisClip", self._span_arg("hisClip") or None))
            elif fn.value == "hisInterpolate":
                self._expect("PUNCT", "(")
                self._expect("PUNCT", ")")
                post.append(("hisInterpolate",))
            elif fn.value in ("sort", "sortr"):
                self._expect("PUNCT", "(")
                tag = "dis"
                if self._at("STRING"):
                    tag = _unescape_string(self._advance().value[1:-1])
                self._expect("PUNCT", ")")
                post.append((fn.value, tag))
            elif fn.value == "first":
                self._expect("PUNCT", "(")
                self._expect("PUNCT", ")")
                post.append(("first",))
            elif fn.value == "hisRollup":
                if rollup is not None:
                    raise HisQueryError("hisRollup may only appear once")
                self._expect("PUNCT", "(")
                fold = self._expect("NAME").value
                if fold not in FOLDS:
                    raise HisQueryError(f"unknown rollup fold {fold!r}; supported: {', '.join(FOLDS)}")
                self._expect("PUNCT", ",")
                interval_tok = self._expect("NUMBER")
                interval_text = interval_tok.value + (interval_tok.unit or "")
                parse_interval(interval_text)  # raises on a bad unit
                self._expect("PUNCT", ")")
                rollup = Rollup(fold, interval_text)
            else:
                raise HisQueryError(
                    f"unsupported function {fn.value!r} at position {fn.pos}; supported: {', '.join(SUPPORTED_CALLS)}"
                )

        tok = self._peek()
        if tok.kind != "EOF":
            raise HisQueryError(f"unexpected {tok.value!r} at position {tok.pos}")
        return Query(mode, node, filter_text, span_text, rollup, self.source, tuple(post))

    def _span_arg(self, fn: str) -> str:
        """The raw text between ( and ), validated as a span if not empty."""
        self._expect("PUNCT", "(")
        start = self._peek().pos
        depth = 0
        while not (self._at("PUNCT", ")") and depth == 0):
            tok = self._advance()
            if tok.kind == "EOF":
                raise HisQueryError(f"unclosed {fn}( - missing ')'")
            if tok.kind == "PUNCT" and tok.value == "(":
                depth += 1
            elif tok.kind == "PUNCT" and tok.value == ")":
                depth -= 1
        close = self._expect("PUNCT", ")")
        text = self.source[start:close.pos].strip()
        if text:
            validate_span_text(text)
        return text

    def _parse_filter(self):
        node = self._parse_and()
        while self._at("or"):
            self._advance()
            node = Or(node, self._parse_and())
        return node

    def _parse_and(self):
        node = self._parse_term()
        while self._at("and"):
            self._advance()
            node = And(node, self._parse_term())
        return node

    def _parse_term(self):
        tok = self._peek()
        if tok.kind == "PUNCT" and tok.value == "(":
            self._advance()
            node = self._parse_filter()
            self._expect("PUNCT", ")")
            return node
        if tok.kind == "not":
            self._advance()
            return Not(self._parse_term())
        if tok.kind == "SPEC":
            self._advance()
            if _xeto_specs().get(tok.value) is None:
                raise HisQueryError(f"unknown Xeto spec {tok.value!r} at position {tok.pos}")
            return Spec(tok.value)
        if tok.kind == "SYMBOL":
            # ^hot-water: a def conjunct - every part present as a tag
            self._advance()
            parts = tok.value[1:].split("-")
            node: object = Has(parts[0])
            for part in parts[1:]:
                node = And(node, Has(part))
            return node
        if tok.kind != "NAME":
            got = tok.value or "end of input"
            raise HisQueryError(f"expected a tag name but found {got!r} at position {tok.pos}")
        name = self._advance().value
        hops: list[str] = []
        while self._at("ARROW"):
            self._advance()
            tok = self._peek()
            if tok.kind != "NAME":
                raise HisQueryError(f"expected a tag name after '->' at position {tok.pos}")
            hops.append(name)
            name = self._advance().value
        leaf: object = Has(name)
        if self._at("OP"):
            op = self._advance().value
            leaf = Cmp(name, op, self._parse_value())
        return Path(tuple(hops), leaf) if hops else leaf

    def _parse_value(self):
        tok = self._advance()
        if tok.kind == "STRING":
            return _unescape_string(tok.value[1:-1])
        if tok.kind == "DATETIME":
            iso, _, tz = tok.value.partition(" ")
            iso = iso.replace("Z", "+00:00")
            return DateTimeLit(iso, tz.strip() or None)
        if tok.kind == "URI":
            return UriLit(re.sub(r"\\(.)", r"\1", tok.value[1:-1]))
        if tok.kind == "NUMBER":
            return Num(float(tok.value), tok.unit)
        if tok.kind == "DATE":
            return DateLit(tok.value)
        if tok.kind == "TIME":
            parts = tok.value.split(":")
            hh = parts[0].zfill(2)
            ss = parts[2] if len(parts) > 2 else "00"
            return TimeLit(f"{hh}:{parts[1]}:{ss}")
        if tok.kind == "true":
            return True
        if tok.kind == "false":
            return False
        if tok.kind == "REF":
            return Ref(tok.value[1:])
        if tok.kind == "null":
            raise HisQueryError(f"comparing to null isn't supported at position {tok.pos}; use 'not <tag>' for a missing tag")
        got = tok.value or "end of input"
        raise HisQueryError(f"expected a value (string, number, date, time, true/false, or @ref) but found {got!r} at position {tok.pos}")


_STR_ESCAPES = {"n": "\n", "t": "\t", "r": "\r", "b": "\b", "f": "\f"}


def _unescape_string(body: str) -> str:
    """Haystack's string escapes: \\n \\t \\r \\b \\f, \\uXXXX (a surrogate pair is one
    character; half of one is an error), and a backslash before anything else."""
    text = re.sub(r"\\(u[0-9A-Fa-f]{4}|.)", lambda m: chr(int(m.group(1)[1:], 16)) if len(m.group(1)) == 5
                  else _STR_ESCAPES.get(m.group(1), m.group(1)), body)
    if re.search("[\ud800-\udfff]", text):
        text = text.encode("utf-16", "surrogatepass").decode("utf-16", "surrogatepass")
        if re.search("[\ud800-\udfff]", text):
            raise HisQueryError(f"half a surrogate pair in string {body!r}")
    return text


SUPPORTED_CALLS = ("hisRead(span)", "hisRollup(fold, interval)", "hisClip([span])", "hisInterpolate()",
                   "sort([tag])", "sortr([tag])", "first()")
# A query is a line someone typed; far past this it is not one, and nothing
# below should be handed it.
MAX_QUERY_CHARS = 1_000_000
_IDENT_CHARS = frozenset("ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789_")


def _lambda_at(source: str) -> int | None:
    """Where a lambda starts - `x =>` or `(a, b) =>` - or None. Walks back
    from each `=>` rather than searching with a pattern: a pattern search
    retries from every character of a long name, which is quadratic in the
    query, and the query is the caller's."""
    arrow = source.find("=>")
    while arrow != -1:
        end = arrow
        while end and source[end - 1].isspace():
            end -= 1
        start = end
        if end and source[end - 1] == ")":
            start -= 1
            while start and source[start - 1] not in "()":
                start -= 1
            if start and source[start - 1] == "(":
                return start - 1
        else:
            while start and source[start - 1] in _IDENT_CHARS:
                start -= 1
            while start < end and source[start] in "0123456789":  # a name doesn't start with a digit
                start += 1
            if start < end:
                return start
        arrow = source.find("=>", arrow + 2)
    return None


def parse_query(source: str) -> Query:
    if not source or not source.strip():
        raise HisQueryError("empty query - try readAll(ahu).hisRead(today)")
    if len(source) > MAX_QUERY_CHARS:
        raise HisQueryError(f"query is {len(source)} characters; the limit is {MAX_QUERY_CHARS}")
    lambda_at = _lambda_at(source)
    if lambda_at is not None:
        # the tokenizer would only say "unexpected character '='" (Baler#18)
        raise HisQueryError(
            f"lambdas (x => ...) aren't supported (position {lambda_at}): this is a "
            f"readAll(filter).hisRead(span) pipeline, not general Axon. Supported calls: {', '.join(SUPPORTED_CALLS)}; "
            "a filter path like equipRef->dis == \"AHU-1\" covers most map/findAll uses"
        )
    query = Parser(source).parse()
    # Semantic checks (id needs a @ref, '<' doesn't apply to refs, ...)
    # live in the compiler; running it here means every error a query can
    # produce surfaces at parse time, before any store is touched.
    compile_filter(query.filter)
    return query


# --- filter -> SPARQL ----------------------------------------------------

PREFIXES = """PREFIX haystack: <urn:baler:haystack#>
PREFIX hunit: <urn:baler:haystack-unit#>
PREFIX htz: <urn:baler:haystack-tz#>
PREFIX xsd: <http://www.w3.org/2001/XMLSchema#>
PREFIX brick: <https://brickschema.org/schema/Brick#>
PREFIX proj: <urn:baler:proj#>
PREFIX td: <urn:baler:td#>
PREFIX owl: <http://www.w3.org/2002/07/owl#>
PREFIX rdfs: <http://www.w3.org/2000/01/rdf-schema#>
PREFIX sh: <http://www.w3.org/ns/shacl#>
PREFIX rdf: <http://www.w3.org/1999/02/22-rdf-syntax-ns#>
"""

# If an ontology has been loaded into the store (RemoteStore.load_ontology
# - queried through Oxigraph's --union-default-graph), every one of its
# subjects is a candidate for a filter, and `readAll(Tag)` or `readAll(not
# point)` would hand back Brick's vocabulary as if it were equipment.
# Schema-level things aren't entities. Two nets, both applied in Python
# after the query (see match_entities) rather than as a per-candidate
# FILTER NOT EXISTS in SPARQL - that clause alone was ~0.4s of every query
# with Brick loaded (measured: 0.03s -> 0.4s on Oxigraph), and it still
# missed Brick's quantity/substance individuals, which are typed as
# brick:Quantity, not owl:Class:
#
#  1. Anything whose IRI is in a namespace that only ever holds vocabulary:
#     Brick itself (classes, tags, shapes, quantities, substances), the
#     REC ontology Brick 1.4 embeds, and the W3C vocabularies. A building
#     entity is never minted there.
#  2. Anything the live graph itself declares as a class or tag - typed as
#     one (owl:Class, brick:Tag, sh:NodeShape, ...) or placed in a
#     hierarchy (subject/object of rdfs:subClassOf / owl:equivalentClass /
#     brick:hasAssociatedTag). That's what catches an extension ontology in
#     its own namespace, which net 1 can't know about.
_VOCABULARY_NAMESPACES = (
    "https://brickschema.org/",
    "https://w3id.org/rec#", "https://w3id.org/rec/", "https://w3id.org/ref#",
    "http://www.w3.org/",
    "http://qudt.org/",
)
_SCHEMA_TYPES = (
    "owl:Class", "owl:ObjectProperty", "owl:DatatypeProperty", "owl:AnnotationProperty", "owl:Ontology",
    "rdfs:Datatype", "rdfs:Class", "sh:NodeShape", "sh:PropertyShape", "brick:Tag", "brick:Quantity", "brick:Substance",
)
_SCHEMA_VALUES = " ".join(_SCHEMA_TYPES)


def _in_vocabulary_namespace(iri: str) -> bool:
    return iri.startswith(_VOCABULARY_NAMESPACES)


XETO_SPECS_PATH = data_path("ontology", "xeto-ph-specs.json")


@lru_cache(maxsize=1)
def _xeto_specs() -> dict[str, list[str]]:
    """ph Xeto spec -> required markers (tools/xeto_specs.py). Empty if the
    table isn't deployed, so spec names fall back to Brick classes only."""
    try:
        with open(XETO_SPECS_PATH, encoding="utf-8") as f:
            return json.load(f)["specs"]
    except OSError:
        return {}


@lru_cache(maxsize=1)
def _specs_by_size() -> list[tuple[str, frozenset[str]]]:
    """ph Xeto specs, most required markers first (ties by name), so the
    first one a record fits is the most specific."""
    specs = _xeto_specs()
    # Specs that differ only in non-marker slots (BoolPoint, NumberPoint and
    # Point all need just `point`) can't be told apart by markers: keep the
    # base one, the shortest name.
    base: dict[frozenset[str], str] = {}
    for q, m in sorted(specs.items(), key=lambda qm: (len(qm[0].split("::")[-1]), qm[0])):
        base.setdefault(frozenset(m), q)
    return sorted(((q, m) for m, q in base.items()), key=lambda qm: (-len(qm[1]), qm[0]))


@lru_cache(maxsize=1)
def markers_of_brick_class() -> dict[str, frozenset[str]]:
    """Brick class -> the Haystack markers the mapping rules mint it from
    (rules/haystack_*_to_brick.yaml reversed), spread over each class's
    Brick aliases and subclasses: what a Brick-only record would carry as
    Haystack tags."""
    from baler import mapping

    vocab = brick_vocab.load()
    out: dict[str, frozenset[str]] = {}
    for path in (mapping.DEFAULT_RULES_PATH, mapping.DEFAULT_RULES_PATH.replace("haystack_to_brick", "haystack_equip_to_brick")):
        try:
            rules = mapping.load_rules(path)
        except FileNotFoundError:
            continue
        for rule in rules:
            for cls in vocab.descendants(rule["brick_class"]) or {rule["brick_class"]}:
                out.setdefault(cls, frozenset(rule["tags"]))
    return out


def warm_caches() -> None:
    """Build the per-process lookup tables now (the vendored Brick, the
    mapping rules reversed, the Xeto spec table: ~0.2 s together) instead of
    inside the first request after a deploy (Baler#107)."""
    brick_vocab.load()
    markers_of_brick_class()
    _specs_by_size()
    _rule_classes_by_tag()


def xeto_spec_for(markers, brick_class: str | None = None) -> str | None:
    """The most specific ph Xeto spec (Baler#22) for a record with these
    Haystack markers, plus those its Brick class implies. Shared by
    haystack_api's `spec` tag and the commissioning inventory, so Brick
    and Haystack stay one model read two ways."""
    return _spec_for(frozenset(markers), brick_class)


@lru_cache(maxsize=8192)
def _spec_for(markers: frozenset[str], brick_class: str | None) -> str | None:
    """xeto_spec_for, memoized: records share a handful of marker sets, and
    the scan over every spec was ~50 us a record (Baler#244)."""
    have = set(markers)
    if brick_class:
        have |= markers_of_brick_class().get(brick_class, frozenset())
    if not have:
        return None
    return next((q for q, need in _specs_by_size() if need <= have), None)


def _looks_like_class(name: str) -> bool:
    """Brick classes are CapitalCase_With_Underscores; Haystack markers are
    lowerCamel with no underscores. So any uppercase letter *or* an
    underscore means "a class name" - which is what lets
    `air_handling_unit` resolve case-insensitively without ever colliding
    with a marker like `ahu`."""
    return "_" in name or any(ch.isupper() for ch in name)


@lru_cache(maxsize=1)
def _rule_classes_by_tag() -> dict[str, frozenset[str]]:
    """Inverse of rules/haystack_*_to_brick.yaml: a Haystack marker -> the
    Brick classes this project's own mapping rules mint from tag sets
    containing it. Sound in this direction (an entity mapping.py typed as
    Fan_Status *was* `fan run sensor`), and it's what makes a marker like
    `run` - which Brick has no tag word for - still find Brick-only points."""
    from baler import mapping

    out: dict[str, set[str]] = {}
    for path in (mapping.DEFAULT_RULES_PATH, mapping.DEFAULT_RULES_PATH.replace("haystack_to_brick", "haystack_equip_to_brick")):
        try:
            rules = mapping.load_rules(path)
        except FileNotFoundError:
            continue
        for rule in rules:
            for tag in rule["tags"]:
                out.setdefault(tag, set()).add(rule["brick_class"])
    return {tag: frozenset(classes) for tag, classes in out.items()}

# Structural markers every Haystack rec of that kind carries, but which a
# BACnet/MQTT-sourced entity here never got as an explicit tag (Windrow pushes
# domain markers like `temp`/`sensor`, not `point`; equip identity is a
# topic_prefix, see ingest.topic_prefix_to_equip_uri). Matching them on
# graph structure too is what makes `point and equipRef==@x` behave the
# way a SkySpark user expects regardless of which source the data came
# from.
# An entity's site, from Brick structure: the Site reaches it through
# containment (Site > Building > Floor > Zone, or equipment's own parts),
# backwards along feeds (an AHU feeds a Floor; a VAV feeds a Zone), and on
# to points. What /api presents as siteRef (haystack_api.build_records).
SITE_MEMBER = "(brick:hasPart|^brick:feeds|brick:hasPoint)+"

_STRUCTURAL_ALIASES = {
    "point": ["?s a td:RawPoint", "?s brick:isPointOf ?{v}"],
    "equipRef": ["?s brick:isPointOf ?{v}"],  # what /api presents as equipRef
    "siteRef": ["?{v} a brick:Site . ?{v} " + SITE_MEMBER + " ?s"],
    "equip": ["?s brick:hasPoint ?{v}"],
    "site": ["?s a brick:Site"],
}


def _sparql_literal(value) -> str:
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, Num):
        return sq.lit(value.val)
    if isinstance(value, (int, float)):
        return sq.lit(value)
    return sq.lit(str(value))


def ref_to_equip_uri(ref: str) -> str:
    """A ref is either a full graph URI (`@urn:equip:fbf/ahu-1`, the way
    this UI's tree links write them) or a bare Haystack id (`@AHU-1`),
    which resolves the same way ingest.link_equip_ref does."""
    if ref.startswith("urn:"):
        return ref
    return f"urn:equip:haystack:{ref}"


_SPARQL_OPS = {"==": "=", "!=": "!=", "<": "<", "<=": "<=", ">": ">", ">=": ">="}


BRICK_NS = "https://brickschema.org/schema/Brick#"
PROJ_NS = "urn:baler:proj#"
TD_NS = "urn:baler:td#"


def _local_name(uri: str) -> str:
    i = max(uri.rfind("#"), uri.rfind("/"), uri.rfind(":"))
    return uri[i + 1 :]


@dataclass
class GraphVocab:
    """What the live graph declares on top of the vendored Brick: a Brick
    extension ontology in its own namespace (the way Brick's extension
    guidance says to write one - `acme:Heat_Recovery_AHU rdfs:subClassOf
    brick:Air_Handling_Unit`, aliases via owl:equivalentClass, tag words via
    brick:hasAssociatedTag), and the PROJ fallback classes mapping.py
    mints. Brick's own triples are skipped when it's loaded: brick_vocab
    already has them, faster, and from the pinned version.

    Built by graph_vocab() from one query per request; folding these hops
    into the class list handed to SPARQL is what lets the compiled filter
    stay a bare `?s a ?c` (any rdfs:subClassOf walk inside the query costs
    1-50s on Oxigraph with the full ontology loaded)."""

    children: dict[str, set[str]] = field(default_factory=dict)  # parent IRI -> direct subclass IRIs
    equivalents: dict[str, set[str]] = field(default_factory=dict)  # IRI -> equivalent IRIs, both directions
    tagged: dict[str, set[str]] = field(default_factory=dict)  # tag word, lower-cased -> class IRIs carrying it
    by_name: dict[str, set[str]] = field(default_factory=dict)  # class local name, lower-cased -> IRIs
    schema_iris: set[str] = field(default_factory=set)  # every IRI declared here as a class, tag, shape, ...

    def add_class(self, iri: str) -> None:
        self.schema_iris.add(iri)
        if not iri.startswith(BRICK_NS):
            self.by_name.setdefault(_local_name(iri).lower(), set()).add(iri)

    def expand(self, class_iris: set[str]) -> set[str]:
        """These classes plus everything the graph declares equivalent to or
        beneath them, transitively - every IRI an entity could be typed as
        and still count as one of them."""
        out, stack = set(), list(class_iris)
        while stack:
            iri = stack.pop()
            if iri in out:
                continue
            out.add(iri)
            stack.extend(self.equivalents.get(iri, ()))
            stack.extend(self.children.get(iri, ()))
        return out

    def classes_named(self, name: str) -> set[str]:
        return set(self.by_name.get(name.lower(), ()))

    def classes_tagged(self, word: str) -> set[str]:
        words = {word.lower(), brick_vocab.HAYSTACK_TO_BRICK_TAG.get(word.lower(), "").lower()}
        out: set[str] = set()
        for w in words:
            out |= self.tagged.get(w, set())
        return out

    def is_schema(self, iri: str) -> bool:
        return iri in self.schema_iris or _in_vocabulary_namespace(iri)


def graph_vocab(store) -> GraphVocab:
    """One query: every hierarchy/alias/tag edge whose subject isn't Brick's
    own, plus every subject typed as a schema-level thing. ~10 ms on
    Oxigraph with the full ontology loaded (Brick's own rows are filtered
    server-side); a handful of rows on a bare entity graph."""
    rows = store.query(
        PREFIXES
        + f"""SELECT ?sub ?p ?obj WHERE {{
            {{ VALUES ?p {{ rdfs:subClassOf owl:equivalentClass brick:hasAssociatedTag }} ?sub ?p ?obj . }}
            UNION
            {{ VALUES ?obj {{ {_SCHEMA_VALUES} }} ?sub rdf:type ?obj . BIND(rdf:type AS ?p) }}
            FILTER(isIRI(?sub) && isIRI(?obj) && !STRSTARTS(STR(?sub), {sq.lit(BRICK_NS)}))
        }}"""
    )
    g = GraphVocab()
    for row in rows:
        sub, p, obj = str(row.sub), _local_name(str(row.p)), str(row.obj)
        if p == "subClassOf":
            g.children.setdefault(obj, set()).add(sub)
            g.add_class(sub)
            g.add_class(obj)
        elif p == "equivalentClass":
            g.equivalents.setdefault(sub, set()).add(obj)
            g.equivalents.setdefault(obj, set()).add(sub)
            g.add_class(sub)
            g.add_class(obj)
        elif p == "hasAssociatedTag":
            g.tagged.setdefault(_local_name(obj).lower(), set()).add(sub)
            g.add_class(sub)
            g.schema_iris.add(obj)
        else:
            g.schema_iris.add(sub)
    return g


class _Compiler:
    """Every leaf test (a tag, a class, a comparison) becomes a *set of
    subjects* - `OPTIONAL { { SELECT DISTINCT ?s (true AS ?mK) WHERE {...}
    } }` - and the boolean expression is composed from `BOUND(?mK)`.
    Each set is computed once and hash-joined to the candidates, so cost
    is O(matching triples), not O(candidates x list size): the same query
    that took 0.4-5s as per-candidate EXISTS clauses is a flat ~0.15s
    here, whether the class list has 5 entries or 1,400. `not` is just
    `!BOUND`, and a comparison on a missing tag is unbound, i.e. false -
    Haystack's semantics for free."""

    def __init__(self, graph: GraphVocab | None = None, prefix: str = "", scope=None, strict: bool = False):
        self.n = 0
        # strict: Haystack's own meaning of a bare name (a marker or a valued
        # tag on the record, plus point/equip/site), as SkySpark and Haxall
        # read it - no Brick class or tag-word expansion. The Haystack API
        # uses it where it must answer exactly as they do (single-node).
        self.strict = strict
        self.prefix = prefix  # keeps a path leaf's variables apart from ours
        self.graph = graph or GraphVocab()
        # baler.scope.Scope or None: every record a path hop reaches must be
        # visible too, or a filter could test tags on records out of scope.
        self.scope = scope
        self.flags: list[tuple[str, str]] = []  # (flag var, pattern that binds ?s)

    def _var(self) -> str:
        self.n += 1
        return f"{self.prefix}v{self.n}"

    def _flag(self, pattern: str) -> str:
        """Register a subject-set and return the boolean expression that
        tests membership."""
        m = f"{self.prefix}m{len(self.flags) + 1}"
        self.flags.append((m, pattern))
        return f"BOUND(?{m})"

    def _any(self, exprs: list[str]) -> str:
        return exprs[0] if len(exprs) == 1 else "(" + " || ".join(exprs) + ")"

    def expr(self, node) -> str:
        if isinstance(node, Has):
            return self._has(node.name)
        if isinstance(node, Cmp):
            return self._cmp(node)
        if isinstance(node, Path):
            return self._path(node)
        if isinstance(node, Spec):
            return self._spec(node.qname)
        if isinstance(node, Not):
            inner = node.node
            if isinstance(inner, Path) and isinstance(inner.leaf, Has):
                # Haystack's `not a->b`: true if the path leads nowhere, or
                # leads (through any Ref of a list) to a record without b -
                # not merely "no Ref leads to one with b".
                return f"((!{self._path(inner, mode='reach')}) || {self._path(inner, mode='lacking')})"
            return f"(!{self.expr(inner)})"
        if isinstance(node, And):
            return f"({self.expr(node.left)} && {self.expr(node.right)})"
        if isinstance(node, Or):
            return f"({self.expr(node.left)} || {self.expr(node.right)})"
        raise HisQueryError(f"cannot compile {node!r}")

    def _typed_as_any(self, class_iris: set[str]) -> str:
        """`?s` is typed as one of these classes or anything the live graph
        declares equivalent to or beneath them (extension classes, PROJ
        classes). Every hop of hierarchy is resolved before SPARQL sees it
        - Brick's own from brick_vocab, the graph's from GraphVocab - so
        this is a bound VALUES list and a single `?s a ?c`. Any formulation
        that walks rdfs:subClassOf inside the query measured 1s-50s on
        Oxigraph with the full ontology loaded."""
        c = self._var()
        members = sq.iris(sorted(self.graph.expand(class_iris)))
        return self._flag(f"VALUES ?{c} {{ {members} }} ?s a ?{c}")

    def _has(self, name: str) -> str:
        vocab = brick_vocab.load()
        parts = [self._flag(f"?s haystack:hasTag {sq.lit(name)}")]
        if re.fullmatch(r"[a-z][A-Za-z0-9_]*", name):
            # A tag with a value (dis:"AHU-1", curVal:72) is present too, not
            # just markers - the Haystack meaning of a bare name. Valued tags
            # live as haystack:<name> literals (ingest._write_tags).
            v = self._var()
            parts.append(self._flag(f"?s haystack:{sq.local(name)} ?{v}"))
        if self.strict:
            for alias in _STRUCTURAL_ALIASES.get(name, []):
                parts.append(self._flag(alias.replace("{v}", self._var())))
            return self._any(parts)
        if _looks_like_class(name):
            canonical = vocab.canonical_class(name)
            # Air_Handling_Unit also finds Rooftop_Unit, DOAS, ... and
            # entities typed with Brick's own alias brick:AHU. A class the
            # live graph declares under this name (an extension's
            # acme:Heat_Recovery_AHU, a PROJ class) matches the same way,
            # case-insensitively, with its own subtree. A name nobody knows
            # (a newer Brick, an ontology-less deployment) is matched as an
            # exact brick:/proj: type.
            brick_names = vocab.descendants(canonical) if canonical else {name}
            iris = {BRICK_NS + n for n in brick_names} | {PROJ_NS + name} | self.graph.classes_named(name)
            parts.append(self._typed_as_any(iris))
        else:
            # A plain word: Brick's own tag vocabulary (`temperature`,
            # `setpoint`, `ahu`) with Haystack spellings mapped (`temp`,
            # `sp`, `cmd`), the tag words an extension declares on its own
            # classes, an extension class spelled as one word (`hru` for
            # acme:HRU - Brick's `ahu` works only because Brick declares a
            # tag:AHU, an extension alias has none), plus this project's
            # mapping rules run backwards.
            classes: set[str] = set()
            tag = vocab.canonical_tag(name)
            if tag:
                classes |= vocab.classes_with_tag(tag)
            for cls in _rule_classes_by_tag().get(name, ()):
                classes |= vocab.descendants(cls) or {cls}
            iris = {BRICK_NS + n for n in classes} | self.graph.classes_tagged(name) | self.graph.classes_named(name)
            if iris:
                parts.append(self._typed_as_any(iris))
        for alias in _STRUCTURAL_ALIASES.get(name, []):
            parts.append(self._flag(alias.replace("{v}", self._var())))
        # A bare capitalized name is the Brick class *or* the ph Xeto spec
        # of that name (Brick + Xeto interop, Baler#9): `Ahu` matches Brick
        # AHUs and anything tagged `equip ahu`.
        for lib in ("ph", "ph.points", "ph.equips.x", "ph.points.x"):
            if f"{lib}::{name}" in _xeto_specs():
                parts.append(self._spec(f"{lib}::{name}"))
                break
        return self._any(parts)

    def _spec(self, qname: str) -> str:
        """A record fits a Xeto spec when it has every marker the spec (and
        what it inherits) requires; each marker matches the way a bare tag
        does, so Brick-typed data fits too. Choices and other non-marker
        slots aren't checked - a structural approximation of Xeto typing."""
        markers = _xeto_specs()[qname]
        return "(" + " && ".join(self._has(m) for m in markers) + ")"

    def _cmp(self, node: Cmp) -> str:
        if node.name == "id":
            if not isinstance(node.value, Ref):
                raise HisQueryError("id must be compared to a @ref, e.g. id == @urn:equip:fbf/ahu-1")
            if node.op not in ("==", "!="):
                raise HisQueryError("id only supports == and !=")
            e = f"(?s = {sq.iri(_uri(node.value.id))})"
            return e if node.op == "==" else f"(!{e})"

        if node.op not in ("==", "!=") and isinstance(node.value, (Ref, bool)):
            raise HisQueryError(f"'{node.op}' can't order {type(node.value).__name__.lower()}s: only ==, != compare them")

        if isinstance(node.value, Ref):
            v = self._var()
            parts = [self._flag(f"?s haystack:{sq.local(node.name)} ?{v} . FILTER(STR(?{v}) = {sq.lit(node.value.id)})")]
            if node.name == "equipRef":
                parts.append(self._flag(f"?s brick:isPointOf {sq.iri(_uri(ref_to_equip_uri(node.value.id)))}"))
            if node.name == "siteRef" and node.value.id.startswith("urn:"):
                site = sq.iri(_uri(node.value.id))
                parts.append(self._flag(f"{site} a brick:Site . {site} {SITE_MEMBER} ?s"))
            e = self._any(parts)
            return e if node.op == "==" else f"({self._has_value(node.name)} && !{e})"

        v = self._var()
        op = _SPARQL_OPS[node.op]
        # A comparison on a missing tag is false in Haystack (so `x != 1`
        # doesn't match recs with no x at all) - an unbound flag is exactly
        # that. It's also false across kinds (`foo < "c"` vs a Number) and
        # across units (`75°F` is not `75`): each value kind gets a typed test.
        val = node.value
        if node.op == "!=":
            # != : the tag exists, and it isn't an equal value of this kind
            eq = self._cmp(Cmp(node.name, "==", val))
            return f"({self._has_value(node.name)} && !{eq})"
        if isinstance(val, Num):
            u = self._var()
            if val.unit:
                # the tag's own unit, or (older data) the entity's point unit
                unit_ok = (f"(EXISTS {{ ?s hunit:{sq.local(node.name)} {sq.lit(val.unit)} }} || "
                           f"(NOT EXISTS {{ ?s hunit:{sq.local(node.name)} ?{u} }} && "
                           f"EXISTS {{ ?s haystack:unit {sq.lit(val.unit)} }}))")
            else:
                unit_ok = f"NOT EXISTS {{ ?s hunit:{sq.local(node.name)} ?{u} }}"
            return self._flag(f"?s haystack:{sq.local(node.name)} ?{v} . FILTER(isNumeric(?{v}) && ?{v} {op} {sq.lit(val.val)} && {unit_ok})")
        if isinstance(val, (DateLit, TimeLit)):
            dtype, shape = ("date", "^[0-9]{4}-[0-9]{2}-[0-9]{2}$") if isinstance(val, DateLit) else ("time", "^[0-9]{2}:[0-9]{2}(:[0-9]{2}([.][0-9]+)?)?$")
            # typed xsd values, or ISO text from older imports - ISO sorts the
            # same lexically, so STR() comparison covers both
            typed = f"(DATATYPE(?{v}) = xsd:{dtype} || (DATATYPE(?{v}) = xsd:string && REGEX(STR(?{v}), {sq.lit(shape)})))"
            return self._flag(f"?s haystack:{sq.local(node.name)} ?{v} . FILTER({typed} && STR(?{v}) {op} {sq.lit(val.text)})")
        if isinstance(val, bool):
            return self._flag(f"?s haystack:{sq.local(node.name)} ?{v} . FILTER(DATATYPE(?{v}) = xsd:boolean && ?{v} {op} {_sparql_literal(val)})")
        if isinstance(val, DateTimeLit):
            cmp = f"?{v} {op} {sq.lit(val.iso)}^^xsd:dateTime"
            tz_ok = ""
            if node.op == "==" and val.tz:
                z = self._var()
                tz_ok = (f" && (NOT EXISTS {{ ?s htz:{sq.local(node.name)} ?{z} }} || "
                         f"EXISTS {{ ?s htz:{sq.local(node.name)} {sq.lit(val.tz)} }})")
            return self._flag(f"?s haystack:{sq.local(node.name)} ?{v} . FILTER(DATATYPE(?{v}) = xsd:dateTime && {cmp}{tz_ok})")
        if isinstance(val, UriLit):
            # only Uri values (stored typed xsd:anyURI), never a Str with the same text
            return self._flag(f"?s haystack:{sq.local(node.name)} ?{v} . FILTER(DATATYPE(?{v}) = xsd:anyURI && STR(?{v}) {op} {sq.lit(val.text)})")
        # strings
        return self._flag(f"?s haystack:{sq.local(node.name)} ?{v} . FILTER(DATATYPE(?{v}) = xsd:string && STR(?{v}) {op} {_sparql_literal(val)})")

    def _has_value(self, name: str) -> str:
        # Haystack's `!=` needs the tag present, in any form Baler recognizes
        # as that tag (a marker, a value, a Brick class/tag, a structural link).
        return self._has(name)


    def _hop(self, name: str, a: str, b: str) -> str:
        """?a's ref tag `name` points at ?b. A ref is stored either as a
        graph edge (equipRef is brick:isPointOf once link_equip_ref
        resolves it) or as the raw Haystack literal, which names the
        entity directly (`urn:...`) or by Haystack id, the way
        ref_to_equip_uri resolves it."""
        r = self._var()
        # Only values shaped like a Ref id are followed (not JSON text from a
        # stored list/dict), and a branch whose IRI didn't build is dropped
        # right there: Oxigraph leaves BIND(IRI(..)) unbound instead of
        # failing, and an unbound end would then join every leaf flag.
        ref_like = f'REGEX(STR(?{r}), "^[A-Za-z0-9_:.~/-]+$")'
        alts = [
            (f'{{ ?{a} haystack:{sq.local(name)} ?{r} . FILTER({ref_like} && STRSTARTS(STR(?{r}), "urn:"))'
             f' BIND(IRI(STR(?{r})) AS ?{b}) FILTER(BOUND(?{b})) }}'),
            (
                f'{{ ?{a} haystack:{sq.local(name)} ?{r} . FILTER({ref_like} && !STRSTARTS(STR(?{r}), "urn:"))'
                f' BIND(IRI(CONCAT("urn:equip:haystack:", STR(?{r}))) AS ?{b}) FILTER(BOUND(?{b})) }}'
            ),
        ]
        if name == "equipRef":
            # The graph link is the equipRef (it's what /api presents); a raw
            # equipRef literal only counts until link_equip_ref has resolved
            # one - otherwise a stale source id would lead somewhere else.
            x = self._var()
            alts = [alt[:-1] + f" FILTER NOT EXISTS {{ ?{a} brick:isPointOf ?{x} }} }}" for alt in alts]
            alts.append(f"{{ ?{a} brick:isPointOf ?{b} }}")
        if name == "siteRef":
            alts.append(f"{{ ?{b} a brick:Site . ?{b} {SITE_MEMBER} ?{a} }}")
        return " UNION ".join(alts)

    def _path(self, node: Path, mode: str = "match") -> str:
        """The hops walk from ?s to the path's end; the leaf compiles on its
        own (a full filter, flags and all) and is then rebound from ?s to
        that end. Everything stays in one flag group, so `not` over a path
        is just !BOUND, and a missing ref is false, as in Haystack. The
        leaf's variables are prefixed and its ?s renamed rather than relying
        on subquery scoping, which rdflib doesn't implement."""
        if (len(node.hops) == 1 and isinstance(node.leaf, Cmp) and node.leaf.name in ("date", "time")
                and isinstance(node.leaf.value, (DateLit, TimeLit))):
            # ts->date / ts->time: the local date or time of a DateTime tag
            # (stored as xsd:dateTime, whose text keeps the local offset)
            dt = self._var()
            start, size = (1, 10) if node.leaf.name == "date" else (12, 8)
            op = _SPARQL_OPS[node.leaf.op]
            return self._flag(f"?s haystack:{sq.local(node.hops[0])} ?{dt} . FILTER(DATATYPE(?{dt}) = xsd:dateTime && "
                              f"SUBSTR(STR(?{dt}), {start}, {size}) {op} {sq.lit(node.leaf.value.text)})")
        if len(node.hops) == 1 and isinstance(node.leaf, (Cmp, Has)) and node.leaf.name == "tz":
            # ts->tz: a DateTime's Haystack timezone name, kept next to it
            z = self._var()
            if isinstance(node.leaf, Has):
                return self._flag(f"?s htz:{sq.local(node.hops[0])} ?{z}")
            if not isinstance(node.leaf.value, str):
                return "false"
            op = _SPARQL_OPS[node.leaf.op]
            return self._flag(f"?s htz:{sq.local(node.hops[0])} ?{z} . FILTER(STR(?{z}) {op} {sq.lit(node.leaf.value)})")
        end = self._var()
        inner = _Compiler(self.graph, prefix=f"{end}_", strict=self.strict)
        rebind = lambda text: re.sub(r"\?s\b", f"?{end}", text)
        body = rebind(inner.expr(node.leaf))
        hops, cur = [], "s"
        for i, name in enumerate(node.hops):
            nxt = end if i == len(node.hops) - 1 else self._var()
            hop = self._hop(name, cur, nxt)
            visible = self.scope.sparql(nxt) if self.scope is not None else None
            hops.append(f"{hop} FILTER({visible})" if visible else hop)
            cur = nxt
        leaf = "".join(
            f" OPTIONAL {{ {{ SELECT DISTINCT ?{end} (true AS ?{m}) WHERE {{ {rebind(pat)} }} }} }}"
            for m, pat in inner.flags
        )
        walk = " ".join(f"{{ {h} }}" for h in hops)
        if mode == "reach":  # the path leads to some record at all
            return self._flag(walk + f" FILTER(BOUND(?{end}))")
        test = f"!({body})" if mode == "lacking" else body
        # BOUND(end): an unbound end would join every leaf flag (Oxigraph
        # leaves a BIND unbound on an IRI it can't build).
        return self._flag(walk + leaf + f" FILTER(BOUND(?{end}) && {test})")


def _uri(text: str) -> str:
    # A bare Haystack id (`@nope`, `@AHU-1`) is no absolute IRI, and Oxigraph refuses the
    # query outright (QA C5: "internal error: SyntaxError ... expected IRI"). It resolves the
    # way ingest files a bare id (ref_to_equip_uri), so an unknown one is simply not found.
    uri = text if sq.scheme_end(text) else ref_to_equip_uri(text)
    if not sq.is_iri(uri):
        raise HisQueryError(f"invalid characters in ref {text!r}")
    return uri


_BOUND = re.compile(r"BOUND\(\?\w+\)")
_BOOL_ONLY = re.compile(r"[()!&|\sFT]*")


def _false_without_flags(expr: str) -> bool:
    """Whether a compiled filter expression is false for a subject in none
    of its leaf sets (every BOUND(?flag) false). Decided only for
    expressions made of nothing but flags, &&, ||, ! and parentheses
    (anything else, e.g. `id ==`'s `?s = <...>`: False, i.e. don't know)."""
    text = _BOUND.sub("F", expr).replace("true", "T").replace("false", "F")
    if not _BOOL_ONLY.fullmatch(text):
        return False
    py = text.replace("&&", " and ").replace("||", " or ").replace("!", " not ").replace("T", " True ").replace("F", " False ")
    return not eval(py, {"__builtins__": {}}, {})  # only True/False/and/or/not/() can reach here


_ANY_FLAG = re.compile(r"[()F|\s]*")
# One triple pattern with ?s as its subject, optionally after one VALUES
# block: what _has/_typed_as_any register for a tag, a class or a marker.
_TERM = r'(?:\?\w+|<[^<>\s"{}]*>|[A-Za-z][\w-]*:[\w-]*|"(?:[^"\\]|\\.)*")'
_SUBJECT_PATTERN = re.compile(r"(?:VALUES \?\w+ \{[^{}]*\} )?\?s (?:a|<[^<>\s]*>|[A-Za-z][\w-]*:[\w-]*) " + _TERM)


def _any_flag(expr: str) -> bool:
    """Whether a compiled filter expression is nothing but leaf-set
    flags or'ed together, i.e. true exactly when any flag is bound."""
    text = _BOUND.sub("F", expr)
    return "F" in text and bool(_ANY_FLAG.fullmatch(text))


# Nested Dict values' nodes (ingest._dict_triples; store.DICT_NS).
DICT_NS = "urn:baler:dict:"


def compile_filter(node, graph: GraphVocab | None = None, scope=None, strict: bool = False) -> str:
    """One SELECT over every subject in the graph. Each leaf test of the
    filter is a subject-set (see _Compiler), left-joined once; the whole
    boolean expression is one FILTER over those flags, so and/or/not
    compose as plain SPARQL &&/||/! with no MINUS juggling.

    `graph` is graph_vocab(store) - pass it when compiling against a live
    store so extension and PROJ classes count as their Brick parents and
    resolve by name; parse_query compiles without it purely to surface
    errors. Ontology-level subjects are *not* filtered here - see
    match_entities, which drops them after the fact (each ?s is judged
    independently, so the result is identical and the query stays a plain
    scan instead of a per-candidate NOT EXISTS)."""
    compiler = _Compiler(graph, scope=scope, strict=strict)
    try:
        body = leaf_logic = compiler.expr(node)
    except sq.SparqlTermError as exc:  # a value no query can hold: the filter's fault, a 400
        raise HisQueryError(str(exc)) from exc
    visible = scope.sparql("s") if scope is not None else None
    if visible:  # the caller's scope, in the query itself (Baler#16)
        body = f"({body}) && ({visible})"
    flags = "\n".join(
        f"  OPTIONAL {{ {{ SELECT DISTINCT ?s (true AS ?{m}) WHERE {{ {pattern} }} }} }}"
        for m, pattern in compiler.flags
    )
    # Records are IRIs, and not nested Dict nodes (urn:baler:dict:, values,
    # never records). match_entities drops the rest, not this query: per
    # candidate, STR(?s) cost Oxigraph a dictionary lookup and even isIRI(?s)
    # a term decode - 1.1 s of a 1.2 s `point` match at 100k points, against
    # ~0.1 s for the match itself (Baler#244). Each ?s is judged on its own,
    # so dropping them after the fact is the same answer.
    if compiler.flags and _any_flag(leaf_logic):
        # Matches exactly when ?s is in some leaf set (`point`, `equip`,
        # `ahu or vav`): the union of the sets is the answer, so neither
        # the flag joins nor every candidate's triples (the ?s ?cp ?co
        # join below, 136k rows for 10k points) are needed. 0.6 s -> 0.2 s
        # for `point` at 10k points (Baler#244). Sets whose pattern binds
        # ?s as a subject already say "is a subject"; any other set (a
        # siteRef walk ends on ?s) asks it per candidate.
        union = " UNION ".join(f"{{ {pattern} }}" for _, pattern in compiler.flags)
        subject = "" if all(_SUBJECT_PATTERN.fullmatch(pattern) for _, pattern in compiler.flags) else \
            " FILTER EXISTS { ?s ?cp ?co }"
        scoped = f" FILTER({visible})" if visible else ""
        return (
            PREFIXES
            + f"SELECT ?s WHERE {{\n  {{ SELECT DISTINCT ?s WHERE {{ {union} }} }}\n"
            + f"  {subject}{scoped}\n}}"
        )
    if compiler.flags and _false_without_flags(leaf_logic):
        # Nothing outside every leaf set can match, so the candidates are
        # those sets' union instead of every subject in the graph - the
        # same answer without the full scan, which was ~0.12 s of every
        # read, even `site` (Baler#107). The ?s ?cp ?co join keeps "is a
        # subject", as the full scan had it (a path can reach a bare object).
        union = " UNION ".join(f"{{ {pattern} }}" for _, pattern in compiler.flags)
        candidates = f"  {{ SELECT DISTINCT ?s WHERE {{ {{ SELECT DISTINCT ?s WHERE {{ {union} }} }} ?s ?cp ?co . }} }}\n"
    else:
        candidates = "  { SELECT DISTINCT ?s WHERE { ?s ?p ?o . } }\n"
    return (
        PREFIXES
        + "SELECT DISTINCT ?s WHERE {\n"
        + candidates
        + (flags + "\n" if flags else "")
        + f"  FILTER({body})\n"
        + "}"
    )


def _has_names(node) -> list[str]:
    if isinstance(node, Has):
        return [node.name]
    if isinstance(node, Not):
        return _has_names(node.node)
    if isinstance(node, Path):
        return _has_names(node.leaf)
    if isinstance(node, (And, Or)):
        return _has_names(node.left) + _has_names(node.right)
    return []


def hints_for_empty_result(node, graph: GraphVocab | None = None) -> list[dict]:
    """Why might this filter have matched nothing? Only Brick-vocabulary
    answers - a class name Brick doesn't have but nearly does
    (Air_Handeling_Unit), a word that's almost a Brick tag (temperture).
    Never raised as an error: the name may be a perfectly good Haystack
    marker this file can't know about. A class or tag word the live graph
    declares (an extension's, a PROJ class) is a real name that simply
    matched nothing - it's never "corrected" to a Brick near-miss."""
    vocab = brick_vocab.load()
    graph = graph or GraphVocab()
    hints = []
    seen = set()
    for name in _has_names(node):
        if name in seen or name in _STRUCTURAL_ALIASES:
            continue
        seen.add(name)
        if _looks_like_class(name):
            if vocab.canonical_class(name) or graph.classes_named(name):
                continue
            suggestions = vocab.suggest_class(name)
        else:
            if vocab.canonical_tag(name) or name in _rule_classes_by_tag() or graph.classes_tagged(name) or graph.classes_named(name):
                continue
            suggestions = vocab.suggest_tag(name)
        if suggestions:
            hints.append({"token": name, "suggestions": suggestions})
    return hints


# --- spans -----------------------------------------------------------------


@dataclass(frozen=True)
class Span:
    start: datetime  # inclusive, aware
    end: datetime  # exclusive, aware
    label: str


_NAMED_SPANS = {
    "today", "yesterday",
    "thisWeek", "lastWeek", "pastWeek", "last7Days",
    "thisMonth", "lastMonth", "pastMonth",
    "thisQuarter", "lastQuarter",
    "thisYear", "lastYear", "pastYear",
}

_DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
_MONTH_RE = re.compile(r"^\d{4}-\d{2}$")
_YEAR_RE = re.compile(r"^\d{4}$")


def _first_of_month(d: date) -> date:
    return d.replace(day=1)


def _add_months(d: date, n: int) -> date:
    """First-of-month arithmetic only - d is always day 1 here."""
    m = d.month - 1 + n
    return date(d.year + m // 12, m % 12 + 1, 1)


def _date_span(text: str, today: date) -> tuple[date, date]:
    """Returns (first date, last date) inclusive, Axon DateSpan-style."""
    if _DATE_RE.match(text):
        d = date.fromisoformat(text)
        return d, d
    if _MONTH_RE.match(text):
        first = date.fromisoformat(text + "-01")
        return first, _add_months(first, 1) - timedelta(days=1)
    if _YEAR_RE.match(text):
        y = int(text)
        return date(y, 1, 1), date(y, 12, 31)

    match text:
        case "today":
            return today, today
        case "yesterday":
            return today - timedelta(days=1), today - timedelta(days=1)
        case "thisWeek":
            # ISO weeks (Monday start). Axon is locale-based; this repo
            # doesn't carry a locale, so it's fixed and documented.
            start = today - timedelta(days=today.weekday())
            return start, start + timedelta(days=6)
        case "lastWeek":
            start = today - timedelta(days=today.weekday() + 7)
            return start, start + timedelta(days=6)
        case "pastWeek":
            return today - timedelta(days=7), today
        case "last7Days":  # not Axon's: seven dates, today the last (pastWeek has eight)
            return today - timedelta(days=6), today
        case "thisMonth":
            first = _first_of_month(today)
            return first, _add_months(first, 1) - timedelta(days=1)
        case "lastMonth":
            first = _add_months(_first_of_month(today), -1)
            return first, _first_of_month(today) - timedelta(days=1)
        case "pastMonth":
            return today - timedelta(days=30), today
        case "thisQuarter":
            first = date(today.year, ((today.month - 1) // 3) * 3 + 1, 1)
            return first, _add_months(first, 3) - timedelta(days=1)
        case "lastQuarter":
            this_first = date(today.year, ((today.month - 1) // 3) * 3 + 1, 1)
            first = _add_months(this_first, -3)
            return first, this_first - timedelta(days=1)
        case "thisYear":
            return date(today.year, 1, 1), date(today.year, 12, 31)
        case "lastYear":
            return date(today.year - 1, 1, 1), date(today.year - 1, 12, 31)
        case "pastYear":  # Haxall's DateSpan.pastYear: this date a year ago (28 Feb for 29 Feb) through today
            try:
                return today.replace(year=today.year - 1), today
            except ValueError:
                return today.replace(year=today.year - 1, day=28), today
    raise HisQueryError(
        f"unknown span {text!r}; use one of {', '.join(sorted(_NAMED_SPANS))}, "
        "a date (2026-09-03), a month (2026-09), a year (2026), or a range (2026-09-01..2026-09-07)"
    )


def _normalize_span_text(text: str) -> str:
    text = text.strip()
    # today() and today are the same thing in Axon.
    return text.removesuffix("()")


def validate_span_text(text: str) -> None:
    resolve_span(text, now=datetime(2000, 1, 1, tzinfo=ZoneInfo("UTC")), tz="UTC")


def resolve_span(text: str | None, now: datetime, tz: str = "UTC") -> Span:
    """`now` may be in any zone; 'today' etc. are computed in `tz`, and the
    returned bounds are midnight-aligned in that zone (so a day span in
    America/New_York is the local calendar day, not the UTC one)."""
    try:
        zone = ZoneInfo(tz)
    except (ZoneInfoNotFoundError, ValueError) as exc:
        raise HisQueryError(f"unknown timezone {tz!r}") from exc
    label = _normalize_span_text(text or DEFAULT_SPAN)
    today = now.astimezone(zone).date()

    if ".." in label:
        a, b = (part.strip() for part in label.split("..", 1))
        if not a or not b:
            raise HisQueryError(f"range {label!r} needs both ends, e.g. 2026-09-01..2026-09-07")
        first, _ = _date_span(_normalize_span_text(a), today)
        _, last = _date_span(_normalize_span_text(b), today)
        if last < first:
            raise HisQueryError(f"range {label!r} ends before it starts")
    else:
        first, last = _date_span(label, today)

    start = datetime(first.year, first.month, first.day, tzinfo=zone)
    end_day = last + timedelta(days=1)
    end = datetime(end_day.year, end_day.month, end_day.day, tzinfo=zone)
    return Span(start, end, label)


# --- execution -------------------------------------------------------------

_MATCHED_PREVIEW = 200


def _point_key(uri: str) -> str:
    """The `point` value GET /history takes back - the same identity POST
    /ingest used (see ingest.topic_to_point_uri)."""
    return uri.removeprefix("urn:point:")


def _infer_kind(rows) -> str | None:
    for _, value in rows:
        if isinstance(value, bool):
            return "Bool"
        if isinstance(value, (int, float)):
            return "Number"
        if value is not None:
            return "Str"
    return None


def match_entities(store, node, graph: GraphVocab | None = None, scope=None, strict: bool = False) -> list[str]:
    """Every entity the filter selects. Ontology-level subjects - Brick's
    own vocabulary when it's loaded, an extension's class/tag declarations
    - are dropped here (see _VOCABULARY_NAMESPACES / GraphVocab.is_schema):
    the compiled query judges each subject independently, so filtering
    after the fact is the same result as excluding them as candidates,
    minus a per-candidate NOT EXISTS that cost ~0.4s per query."""
    graph = graph if graph is not None else graph_vocab(store)
    query = compile_filter(node, graph, scope, strict=strict)
    if hasattr(store, "iter_tsv"):  # TSV terms: an IRI is `<...>`, a blank node `_:b`, a literal `"..."`
        found = (t[1:-1] for t in (row[0] for row in store.iter_tsv(query)) if t[:1] == "<")
    else:  # rdflib terms
        found = (str(t) for t in (row.s for row in store.query(query)) if type(t).__name__ == "URIRef")
    return sorted(uri for uri in found if not uri.startswith(DICT_NS) and not graph.is_schema(uri))


def visible_uris(store, uris: list[str], scope) -> list[str]:
    """The given entities the scope lets the caller see, in order - the
    same rule graph reads apply (Scope.sparql), for reads by id."""
    expr = scope.sparql("s") if scope is not None else None
    if not expr or not uris:
        return list(uris)
    rows = store.query(f"SELECT ?s WHERE {{ VALUES ?s {{ {sq.iris(_uri(u) for u in uris)} }} FILTER({scope.sparql('s')}) }}")
    seen = {str(r.s) for r in rows}
    return [u for u in uris if u in seen]


def expand_to_points(store, entity_uris: list[str]) -> list[str]:
    """Points among the matches, plus every point of any matched equip
    (walking owl:sameAs merges the same way ingest.points_of_equip does).
    Two simple queries rather than one clever UNION/BIND - the plain
    version has no unbound-variable corner cases to get wrong."""
    if not entity_uris:
        return []
    points = {uri for uri in entity_uris if uri.startswith("urn:point:")}
    values = sq.iris(_uri(u) for u in entity_uris)
    query = (
        PREFIXES
        + f"""SELECT DISTINCT ?point WHERE {{
            VALUES ?m {{ {values} }}
            ?m owl:sameAs* ?e .
            ?e brick:hasPoint ?point .
        }}"""
    )
    if hasattr(store, "iter_tsv"):  # 100k points: 0.46 s as TSV, 0.79 s as JSON rows (Baler#244)
        points.update(t[1:-1] for t in (row[0] for row in store.iter_tsv(query)) if t[:1] == "<")
    else:
        points.update(str(row.point) for row in store.query(query))
    return sorted(points)


# describe_points' predicates, by the field each fills.
_DESCRIBE_PREDICATES = {
    "http://www.w3.org/1999/02/22-rdf-syntax-ns#type": "types", "urn:baler:haystack#hasTag": "tags",
    TD_NS + "sourceTopic": "topic", "urn:baler:haystack#dis": "dis", "urn:baler:haystack#unit": "unit",
    "urn:baler:haystack#kind": "kind", BRICK_NS + "isPointOf": "equips",
}
_EQUIP_DIS = "urn:baler:describe:equipDis"


def _describe_rows(store, query: str):
    """describe_points' (point, predicate, object, equip) rows, objects
    decoded as SparqlRow does. From Oxigraph as TSV when the store offers
    it: for 10k points (156k rows) the JSON result and a SparqlRow per row
    were most of a readAll(equip).hisRead(today) (Baler#244)."""
    if hasattr(store, "iter_tsv"):
        from baler.remote_store import parse_term, typed_value

        for row in store.iter_tsv(query):
            point, p, o = row[0][1:-1], row[1][1:-1], row[2]
            if o[0] == "<" or o[-1] == '"' and "\\" not in o:
                o = o[1:-1]
            else:
                v, kind, dt = parse_term(o)
                o = typed_value(v, kind, dt)
            e = row[3][1:-1] if len(row) > 3 and row[3] else None
            yield point, p, o, e
        return
    for row in store.query(query):
        yield str(row.point), str(row.p), row.o, (str(row.e) if getattr(row, "e", None) is not None else None)


def describe_points(store, point_uris: list[str]) -> dict[str, dict]:
    if not point_uris:
        return {}
    values = sq.iris(_uri(u) for u in point_uris)
    # Plain triples, gathered here. (One GROUP BY row per point over seven
    # OPTIONALs multiplied every point's tags by its types before
    # GROUP_CONCAT folded them back up: ~0.3 s of Oxigraph time for 800
    # points, a third of a whole readAll(equip).hisRead(today), Baler#107.)
    preds = sq.iris(_DESCRIBE_PREDICATES)
    query = (
        PREFIXES
        + f"""SELECT ?point ?p ?o ?e WHERE {{
            VALUES ?point {{ {values} }}
            {{ VALUES ?p {{ {preds} }} ?point ?p ?o }}
            UNION
            {{ ?point brick:isPointOf ?e . ?e haystack:dis ?o . BIND({sq.iri(_EQUIP_DIS)} AS ?p) }}
        }}"""
    )
    found: dict[str, dict] = {}
    for point, p, o, e in _describe_rows(store, query):
        f = found.get(point)
        if f is None:
            f = found[point] = {"types": set(), "tags": set(), "equips": set(), "equipDis": {}}
        if p == _EQUIP_DIS:
            f["equipDis"].setdefault(e, o)
            continue
        field_ = _DESCRIBE_PREDICATES.get(p)
        if field_ in ("types", "tags", "equips"):
            f[field_].add(str(o))
        elif field_ is not None:
            f.setdefault(field_, o)
    out: dict[str, dict] = {}
    for uri, f in found.items():
        types = sorted(f["types"])
        # Any ontology class the point is typed with - Brick's, an
        # extension's, a PROJ fallback - but not Baler's own
        # bookkeeping types (td:RawPoint). A real Brick class first, then an
        # extension's, then PROJ, when a point somehow has more than one.
        classes = sorted(
            (t for t in types if not t.startswith(TD_NS)),
            key=lambda t: (not t.startswith(BRICK_NS), t.startswith(PROJ_NS), t),
        )
        brick_classes = [_local_name(t) for t in classes]
        topic = f.get("topic")
        equip = min(f["equips"]) if f["equips"] else None
        dis_tag = f.get("dis")
        dis = dis_tag or (str(topic).rsplit("/", 1)[-1] if topic else _local_name(uri))
        equip_dis = f["equipDis"].get(equip) if equip else None
        equip_dis = equip_dis or (equip.replace("urn:equip:", "", 1) if equip else None)
        unit = f.get("unit")
        kind = f.get("kind")
        out[uri] = {
            "id": uri,
            "point": _point_key(uri),
            "dis": str(dis),
            "_dis_from_tag": dis_tag is not None,
            "unit": str(unit) if unit else None,
            "kind": str(kind) if kind else None,
            "brickClass": brick_classes[0] if brick_classes else None,
            "tags": sorted(f["tags"]),
            "equip": equip,
            "equipDis": str(equip_dis) if equip_dis else None,
        }
    for uri in point_uris:
        out.setdefault(uri, {
            "id": uri, "point": _point_key(uri), "dis": _local_name(uri), "_dis_from_tag": False, "unit": None, "kind": None,
            "brickClass": None, "tags": [], "equip": None, "equipDis": None,
        })
    return out


_INTERPOLATE_MAX = 500_000  # values hisInterpolate may produce in total


def _interpolate(history: list[dict], times: list[float]) -> list[dict]:
    """One series at every timestamp in `times` within its own first..last:
    linear between numbers, the previous value otherwise (bools, text)."""
    if not history:
        return []
    out, j = [], 0
    first, last = history[0]["ts"], history[-1]["ts"]
    for t in times:
        if t < first or t > last:
            continue
        while j + 1 < len(history) and history[j + 1]["ts"] <= t:
            j += 1
        a = history[j]
        b = history[j + 1] if j + 1 < len(history) else a
        va, vb = a["value"], b["value"]
        numeric = all(isinstance(v, (int, float)) and not isinstance(v, bool) for v in (va, vb))
        if a["ts"] == t or b["ts"] == a["ts"] or not numeric:
            out.append({"ts": t, "value": va if a["ts"] <= t else vb})
        else:
            out.append({"ts": t, "value": va + (vb - va) * (t - a["ts"]) / (b["ts"] - a["ts"])})
    return out


def _apply_post(series: list[dict], post: tuple, now: datetime, tz: str) -> list[dict]:
    """The calls after hisRead/hisRollup, in order (Baler#18)."""
    for step in post:
        name = step[0]
        if name in ("sort", "sortr"):
            tag = step[1]

            def key(s, tag=tag):
                v = s.get(tag) if tag in s else (tag if tag in (s.get("tags") or []) else None)
                return (v is None, str(v).lower() if v is not None else "")

            series = sorted(series, key=key, reverse=(name == "sortr"))
            if name == "sortr":  # missing values still last
                series = [s for s in series if key(s)[0] is False] + [s for s in series if key(s)[0] is True]
        elif name == "first":
            series = series[:1]
        elif name == "hisClip":
            if step[1]:
                span = resolve_span(step[1], now, tz)
                lo, hi = span.start.timestamp(), span.end.timestamp()
                series = [{**s, "history": [h for h in s["history"] if lo <= h["ts"] < hi]} for s in series]
            # no span: hisRead already returns only its span - nothing to trim
        elif name == "hisInterpolate":
            times = sorted({h["ts"] for s in series for h in s["history"]})
            if len(times) * max(len(series), 1) > _INTERPOLATE_MAX:
                raise HisQueryError(
                    f"hisInterpolate would produce {len(times) * len(series):,} values (limit {_INTERPOLATE_MAX:,}); "
                    "narrow the filter or span, or hisRollup first"
                )
            series = [{**s, "history": _interpolate(s["history"], times)} for s in series]
    return series


def _read_history(ts_conn, point_uris: list[str], date_span: Span, rollup_spec_in: Rollup | None, tz: str, limit: int,
                  max_samples: int | None) -> tuple[dict, dict | None, int]:
    """run_query's history half: (history by point, the rollup applied or
    None, the per-point raw limit used)."""
    from baler import timeseries

    rollup = None
    rollup_spec = rollup_spec_in
    auto_secs = None
    if rollup_spec is None and max_samples:
        auto_secs = auto_interval((date_span.end - date_span.start).total_seconds(), len(point_uris), max_samples)
        if auto_secs is not None:
            rollup_spec = Rollup("avg", f"{auto_secs // 60}min" if auto_secs % 60 == 0 else f"{auto_secs}s")
    if rollup_spec:
        interval = parse_interval(rollup_spec.interval)
        try:
            with tracer.start_as_current_span("hisquery.read_rollup") as sp:
                sp.set_attribute("points", len(point_uris))
                sp.set_attribute("interval", interval.text)
                history = {
                    uri: (rows, False)
                    for uri, rows in timeseries.read_rollup(
                        ts_conn, point_uris, date_span.start, date_span.end, rollup_spec.fold,
                        interval.seconds, interval.months, tz, epoch=True,
                    ).items()
                }
        except ValueError as exc:
            raise HisQueryError(str(exc)) from exc
        rollup = {"fold": rollup_spec.fold, "interval": interval.text, "auto": auto_secs is not None}
    else:
        with tracer.start_as_current_span("hisquery.read_range_many") as sp:
            sp.set_attribute("points", len(point_uris))
            # the per-point limit is also a share of the request's budget, so a
            # raw read can't add up to millions of rows across many points (#33)
            if max_samples and point_uris:
                limit = min(limit, max(_AUTO_MIN_PER_SERIES, max_samples // len(point_uris)))
            history = timeseries.read_range_many(ts_conn, point_uris, date_span.start, date_span.end, limit, with_quality=True)

    return history, rollup, limit


def run_query(store, ts_conn, query: Query, now: datetime, tz: str = "UTC", limit: int = DEFAULT_LIMIT, scope=None,
              max_samples: int | None = None, series_limit: int | None = None, after: str | None = None) -> dict:
    """The whole read(...).hisRead(...).hisRollup(...) pipeline against
    live stores. Raises HisQueryError for a `read` (singular) that matches
    nothing - Axon's read() throws UnknownRecErr for the same case; a
    readAll with no matches is an empty, successful result.

    `series_limit` bounds the points read (None: all): the page is the
    first that many points, in point-id order, after the point id `after`.
    The result's `pointCount` is every point the expression reaches, and
    `after` is the page's last point id when more follow (pass it back as
    `after`), else None. Describing, labelling and reading history only
    happen for the page, so a page costs the same at any graph size. The
    page's series are still sorted for display (equip, dis), and post
    calls (sort, hisInterpolate, ...) apply to the page."""
    from baler import timeseries

    date_span = resolve_span(query.span_text, now, tz)
    with tracer.start_as_current_span("hisquery.graph_vocab"):
        graph = graph_vocab(store)
    with tracer.start_as_current_span("hisquery.match_entities") as sp:
        # baler.scope.Scope: the caller's sites only, applied in the query
        matched = match_entities(store, query.filter, graph, scope)
        sp.set_attribute("matched", len(matched))
    if query.mode == "read":
        if not matched:
            raise NoMatchError(f"read({query.filter_text}): no rec matches")
        matched = matched[:1]

    with tracer.start_as_current_span("hisquery.expand_to_points") as sp:
        point_uris = expand_to_points(store, matched)
        if scope is not None:
            point_uris = scope.filter(point_uris)
        sp.set_attribute("points", len(point_uris))
    point_count = len(point_uris)
    if after is not None:
        point_uris = point_uris[bisect.bisect_right(point_uris, after):]
    next_after = None
    if series_limit is not None and len(point_uris) > series_limit:
        point_uris = point_uris[:series_limit]
        next_after = point_uris[-1]
    # The points' graph metadata (Oxigraph) and their history (Postgres)
    # don't depend on each other: describe_points runs on its own thread
    # while this one reads labels and history, instead of one after the
    # other (each was ~0.5-1 s of a 5k-point readAll(equip) under load,
    # Baler#244).
    parent = otel_context.get_current()

    def describe():
        with tracer.start_as_current_span("hisquery.describe_points", context=parent):
            return describe_points(store, point_uris)

    side = ThreadPoolExecutor(max_workers=1)
    try:
        meta_f = side.submit(describe)
        # Computed points (derivation_engine) carry unit/label only on their
        # history rows, never as graph tags - without this they'd chart as an
        # unlabelled "mock-ahu-1" with no unit.
        with tracer.start_as_current_span("hisquery.read_point_labels"):
            labels = timeseries.read_point_labels(ts_conn, point_uris)
        history, rollup, limit = _read_history(ts_conn, point_uris, date_span, query.rollup, tz, limit, max_samples)
        meta = meta_f.result()
    finally:
        side.shutdown(wait=True)
    for uri, (unit, label) in labels.items():
        info = meta[uri]
        if not info["unit"] and unit:
            info["unit"] = unit
        if label and not info["_dis_from_tag"]:
            info["dis"] = label

    series = []
    for uri in point_uris:
        info = dict(meta[uri])
        info.pop("_dis_from_tag")
        rows, truncated = history.get(uri, ([], False))
        if rollup:
            info["kind"] = "Number"
        elif not info.get("kind"):
            info["kind"] = _infer_kind((r[0], r[1]) for r in rows)
        # rollup rows already carry Unix seconds (read_rollup epoch=True).
        # Raw rows carry their quality flag (#183), shown only when set;
        # rollups fold every sample, flagged or not (see docs/quality).
        info["history"] = ([{"ts": ts, "value": value} for ts, value in rows] if rollup
                           else [{"ts": ts.timestamp(), "value": value} | ({"quality": q} if q else {}) for ts, value, q in rows])
        info["truncated"] = truncated
        series.append(info)
    series.sort(key=lambda s: ((s["equipDis"] or ""), s["dis"], s["id"]))
    series = _apply_post(series, query.post, now, tz)

    return {
        "expr": query.source,
        "mode": query.mode,
        "filter": query.filter_text,
        "span": {"start": date_span.start.timestamp(), "end": date_span.end.timestamp(), "label": date_span.label, "tz": tz},
        "rollup": rollup,
        "limit": limit,
        "matched": matched[:_MATCHED_PREVIEW],
        "matchedCount": len(matched),
        "pointCount": point_count,
        "seriesLimit": series_limit,
        "after": next_after,
        # Like a Haystack read page's grid meta (#280): a cut-short page
        # says so in words, not only by a non-null `after`.
        "incomplete": f"seriesLimit of {series_limit} reached; pass after to read on" if next_after else None,
        "hints": hints_for_empty_result(query.filter, graph) if not matched else [],
        "series": series,
    }


def compact_series(result: dict) -> dict:
    """/his?compact=1: each series' history as two parallel arrays,
    {"ts": [...], "value": [...]}, instead of one {"ts", "value"} object per
    sample - the same data in about half the bytes (readAll(equip) for a day
    is 3+ MB in the default form, Baler#107), and quicker to encode. Whole-
    second timestamps go as integers. In place; returns `result`."""
    for s in result["series"]:
        hist = s["history"]
        s["history"] = {"ts": [int(h["ts"]) if h["ts"] == int(h["ts"]) else h["ts"] for h in hist],
                        "value": [h["value"] for h in hist]}
        if any("quality" in h for h in hist):  # a third parallel array, only when something is flagged
            s["history"]["quality"] = [h.get("quality") for h in hist]
    return result


# --- rollup intervals ------------------------------------------------------


@dataclass(frozen=True)
class Interval:
    text: str
    seconds: int | None  # fixed-length intervals
    months: int | None  # calendar intervals (mo/yr)


_INTERVAL_RE = re.compile(r"^(\d+)([A-Za-z]+)$")

# The calendar buckets Postgres date_trunc can cut (timeseries.read_rollup):
# month, quarter, year. Checked here, at parse time, so `2mo` is a 400
# whether or not the filter matches anything - read_rollup never runs on
# an empty match, so a check there alone would let it through as a 200.
_CALENDAR_MONTHS = {1, 3, 12}


def parse_interval(text: str) -> Interval:
    m = _INTERVAL_RE.match(text.strip())
    if not m:
        raise HisQueryError(f"bad interval {text!r}; expected e.g. 15min, 1hr, 1day, 1wk, 1mo")
    n, unit = int(m.group(1)), m.group(2)
    if n <= 0:
        raise HisQueryError(f"interval {text!r} must be positive")
    if unit not in _UNIT_SECONDS:
        raise HisQueryError(f"unknown interval unit {unit!r}; supported: {', '.join(_UNIT_SECONDS)}")
    secs = _UNIT_SECONDS[unit]
    if secs is None:
        months = n * (12 if unit == "yr" else 1)
        if months not in _CALENDAR_MONTHS:
            raise HisQueryError(f"calendar rollups support 1mo, 3mo, and 1yr/12mo only, not {text!r}")
        return Interval(text, None, months)
    return Interval(text, n * secs, None)
