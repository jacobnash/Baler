"""
The Project Haystack HTTP API, served from Baler's own stores, so
anything that speaks Haystack (SkySpark, Haxall's haystack connector,
nhaystack's client side, pyhaystack, phable, openhay's `hay`) can point at
Baler by changing only the host:

    GET/POST /api/{project}/{op}      (SkySpark layout; `/api/{op}` also works)

Wire formats, value types and the SCRAM math come from `openhay` (Rust core,
BSD-3). This file is only the mapping onto Baler's storage:

  - Records are rebuilt from the entity graph. `haystack:hasTag` becomes a
    Marker, `haystack:<tag>` literals become values, `rdf:type` becomes
    `brickClass`, and `brick:isPointOf` becomes `equipRef`. `point` and
    `equip` come from the URI kind. `curVal` and `unit` come from the
    newest history sample.
  - Filters go through hisquery's parser and SPARQL compiler, so a filter
    matches Haystack markers, Brick classes and Brick tag words exactly as
    `/ingest/his` does, including `->` tag paths (`equipRef->ahu`), units,
    date/time/uri literals and `^symbol` terms.
  - Ref ids are the entity URIs with every character outside Haystack's
    ref alphabet escaped as `~XX` (reversible, see uri_to_ref).
  - Auth: Haystack clients log in with HELLO/SCRAM against the *existing*
    users table. Baler's password hash (`salt$PBKDF2-SHA256`, 600k
    rounds, 32-byte key) is exactly SCRAM's SaltedPassword, so no password
    reset or new column is needed. A successful login returns the normal
    session JWT as the Haystack `authToken`. The gateway verifies it on
    every later request (`BEARER authToken=<jwt>` or plain `Bearer <jwt>`,
    so OAuth-style API-key clients work too).

Site scoping (scope.py): once any site owns a topic prefix, every read,
history, nav and watch op only sees points/equipment under the caller's
sites' prefixes; anything else reads as missing.

Deliberately unsupported: `invokeAction`. Baler records carry no
`actions` grid and there is no Axon to run one, so it answers with an error
grid saying so, and `ops` doesn't advertise it (docs-site haystack-api.mdx).
"""

from __future__ import annotations

import argparse
import bisect
import functools
import hmac
import json
import math
import os
import re
import threading
import time as _time
import traceback
from concurrent.futures import ThreadPoolExecutor
from datetime import date, datetime, time, timedelta, timezone
from http.server import ThreadingHTTPServer
from urllib.parse import parse_qsl, quote, urlencode, urlsplit

import openhay as oh

from baler import auth, gateway_auth, hisquery, mfa, timeseries, tracing, warmup
from baler import point_write as pw
from baler import sparql_terms as sq
from baler._paths import data_path
from baler.http_handler_base import BaseAPIHandler, gzip_pieces, maybe_gzip, wants_gzip
from baler.remote_store import parse_term, typed_value
from baler.scope import EVERYTHING, Scope, claims_from_header, scope_for
from baler.timeseries import connect_pool, read_latest_many

tracer = tracing.get_tracer(__name__)

SPEC_PATH = data_path("haystack-api-openapi.yaml")
DEFAULT_TZ = os.environ.get("BALER_TZ") or "UTC"
HIS_LIMIT = hisquery.MAX_LIMIT
# read-by-filter's page size when the request names no `limit` (Baler#244):
# about 0.6 s a page at 100k points. 0 turns it off (one grid of everything,
# as before), for a client that can't follow `after`.
READ_LIMIT = int(os.environ.get("BALER_READ_LIMIT") or "1000")

HAYSTACK_NS = "urn:baler:haystack#"
HUNIT_NS = "urn:baler:haystack-unit#"
HTZ_NS = "urn:baler:haystack-tz#"
HORDER_NS = "urn:baler:haystack-order#"
DICT_NS = "urn:baler:dict:"
XSD = "http://www.w3.org/2001/XMLSchema#"
BRICK_NS = hisquery.BRICK_NS
TD_NS = "urn:baler:td#"
RDF_TYPE = "http://www.w3.org/1999/02/22-rdf-syntax-ns#type"

# Raw tags we never echo back verbatim: identity and references are
# recomputed from the graph (a pulled record's original `id`/`equipRef`
# point at the *source* server's ids, not ours), and live values come from
# history, not a snapshot taken at pull time.
_RECOMPUTED_TAGS = {"id", "equipRef", "siteRef", "spaceRef", "curVal", "writeVal", "unit", "mod"}

OPS = [
    ("about", "Summary information for server"),
    ("ops", "Operations supported by this server"),
    ("formats", "Grid data formats supported by this server"),
    ("read", "Read records by id or filter"),
    ("nav", "Navigate record tree"),
    ("hisRead", "Read time series history data"),
    ("hisWrite", "Write time series history data"),
    ("watchSub", "Subscribe to watch"),
    ("watchUnsub", "Unsubscribe from watch"),
    ("watchPoll", "Poll watch for changes"),
    ("close", "Close the current session"),
    ("defs", "Read def records from the Haystack 4 namespace"),
    ("libs", "Read lib def records"),
    ("filetypes", "Read filetype def records"),
]
DEFS_OPS = {"defs", "libs", "filetypes"}
_BRICK_LINK_TAGS = {BRICK_NS + "hasPart": "brickHasPart", BRICK_NS + "feeds": "brickFeeds"}
_FILETYPES_SERVED = {"filetype:zinc", "filetype:json", "filetype:trio", "filetype:csv"}
_MIME_FMT = {"text/zinc": "zinc", "text/trio": "trio", "text/csv": "csv", "text/plain": "zinc", "text/*": "zinc",
             "*/*": "zinc"}


def negotiate(accept: str | None, flavor: str = "hayson") -> str | None:
    """The response format for an Accept header, or None for 406 (QA C7). RFC 9110 q-values
    (the highest wins, q=0 refuses; a tie goes to the first listed), and `application/json;v=3`
    asks for Haystack 3's JSON (`"s:"`, `"n:"` strings), `v=4` for Hayson; a bare
    application/json answers in the request's own JSON flavor."""
    if not accept or not accept.strip():
        return "zinc"
    best = None
    for i, part in enumerate(accept.split(",")):
        mime, *params = (x.strip() for x in part.split(";"))
        mime = mime.lower()
        kv = dict(p.split("=", 1) for p in params if "=" in p)
        try:
            q = float(kv.get("q", "1"))
        except ValueError:
            q = 1.0
        if q <= 0:
            continue
        if mime in ("application/json", "application/vnd.haystack+json", "application/*"):
            v = kv.get("v", "").strip()
            # a version Baler doesn't write is not acceptable (QA regression 9: v=9 was served as v4)
            fmt = "json3" if v == "3" else "hayson" if v == "4" else flavor if not v else None
        else:
            fmt = _MIME_FMT.get(mime)
        if fmt is not None and (best is None or q > best[0]):
            best = (q, i, fmt)
    return best[2] if best else None


WRITE_OPS = {"hisWrite", "pointWrite", "invokeAction"}
# What a request body may be (C3): anything else is 415, not a guess. No Content-Type at all is sniffed.
_BODY_MIMES = ("text/zinc", "text/plain", "text/trio", "application/json", "application/vnd.haystack")
MAX_REQUEST_BODY = int(os.environ.get("BALER_HAYSTACK_MAX_BODY") or 256 * 1024 * 1024)
# Ops that return no point/equip data, so need no site scope lookup.
_DATA_FREE_OPS = {"about", "ops", "formats", "close", "watchUnsub"} | DEFS_OPS


INVOKE_ACTION_UNSUPPORTED = (
    "invokeAction is not supported: Baler records define no actions (there is no "
    "Axon to run them). Command a point with pointWrite instead."
)


class OpError(Exception):
    """Rendered as a Haystack error grid (HTTP 200, `err` meta), per spec."""


# --------------------------------------------------------------------------- refs

_REF_SAFE = frozenset("abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789_:-.")
_REF_ESCAPES = {c: f"~{c:02X}" for c in range(128) if chr(c) not in _REF_SAFE}


def uri_to_ref(uri: str) -> str:
    """`urn:point:fbf/ahu-3/analogValue,1` -> `urn:point:windrow~2Fahu-3~2FanalogValue~2C1`.
    Haystack ref ids allow only `[A-Za-z0-9_:\\-.~]`, so everything else (and
    `~` itself) is escaped byte-wise as `~XX`. An ASCII URI (all of them,
    in practice) goes through one str.translate; the per-character loop
    was ~20 us a ref, 0.4 s of a 10k-point read (Baler#244)."""
    if uri.isascii():
        return uri.translate(_REF_ESCAPES)
    out = []
    for ch in uri:
        if ch in _REF_SAFE:
            out.append(ch)
        else:
            out.extend(f"~{b:02X}" for b in ch.encode("utf-8"))
    return "".join(out)


def _decode_refs(node):
    """A filter's @refs are ids as this API hands them out (`~XX`-escaped
    URIs); the graph wants the URIs. Unescaped ids pass through unchanged."""
    if isinstance(node, hisquery.Cmp) and isinstance(node.value, hisquery.Ref):
        return hisquery.Cmp(node.name, node.op, hisquery.Ref(ref_to_uri(node.value.id)))
    if isinstance(node, hisquery.Path):
        return hisquery.Path(node.hops, _decode_refs(node.leaf))
    if isinstance(node, hisquery.Not):
        return hisquery.Not(_decode_refs(node.node))
    if isinstance(node, (hisquery.And, hisquery.Or)):
        return type(node)(_decode_refs(node.left), _decode_refs(node.right))
    return node


def ref_to_uri(ref: str) -> str:
    ref = ref.lstrip("@")
    raw = bytearray()
    i = 0
    while i < len(ref):
        if ref[i] == "~" and i + 3 <= len(ref):
            try:
                raw.append(int(ref[i + 1:i + 3], 16))
                i += 3
                continue
            except ValueError:
                pass
        raw.extend(ref[i].encode("utf-8"))
        i += 1
    return raw.decode("utf-8", errors="replace")


# --------------------------------------------------------------------------- records


def _kind_of(uri: str) -> str | None:
    if uri.startswith("urn:point:"):
        return "point"
    if uri.startswith("urn:equip:"):
        return "equip"
    if uri.startswith("urn:site:"):
        return "site"
    return None


def _literal(value, datatype: str | None = None):
    """A stored literal -> a Haystack value. RemoteStore already hands back
    int/float/str; rdflib (tests, in-memory Store) hands back Literals. The
    datatype (projected by build_records' query, so it survives either
    store) restores what ingest typed: Refs, dates and times."""
    dt = str(datatype or "")
    if dt == HAYSTACK_NS + "Ref":
        rid = str(value)
        return oh.Ref(uri_to_ref(rid if rid.startswith("urn:") else f"urn:equip:haystack:{rid}"))
    if dt == XSD + "anyURI":
        return oh.Uri(str(value))
    if dt == HAYSTACK_NS + "Zinc":  # Symbol, Coord, XStr, List, Grid (ingest.Zinc)
        return oh.from_zinc(str(value))
    if dt == XSD + "boolean":  # Oxigraph's TSV hands back "true"/"false" text
        return value is True or str(value).lower() in ("true", "1")
    if dt in (XSD + "date", XSD + "time", XSD + "dateTime"):
        if hasattr(value, "toPython"):
            value = value.toPython()
        if isinstance(value, str):
            parse = {XSD + "date": date.fromisoformat, XSD + "time": time.fromisoformat,
                     XSD + "dateTime": datetime.fromisoformat}[dt]
            value = parse(value.replace("Z", "+00:00"))
        if isinstance(value, datetime) and value.tzinfo is None:
            value = value.replace(tzinfo=timezone.utc)
        return value
    if hasattr(value, "toPython"):
        value = value.toPython()
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)):
        return oh.Number(float(value))
    if isinstance(value, datetime):
        return value if value.tzinfo else value.replace(tzinfo=timezone.utc)
    return str(value)


def _triples_of(store, uris):
    """(subject, predicate, object, object is an IRI, object's datatype) for
    every triple of the VALUES-listed subjects, in one round trip. Against
    Oxigraph the raw JSON bindings already say what kind of term each object
    is and its datatype; projecting isIRI()/DATATYPE() as extra columns
    nearly doubled the result (7.5 MB vs 4 MB for 800 points) and its parse,
    Baler#107. Objects decode as RemoteStore's SparqlRow does (numbers to
    int/float, everything else its lexical form). TSV rather than JSON
    where the store offers it: half the bytes and half of Oxigraph's time
    for 10k points (Baler#244); the subject and predicate are always IRIs,
    so only the object needs decoding."""
    values = sq.iris(uris)
    query = f"SELECT ?s ?p ?o WHERE {{ VALUES ?s {{ {values} }} ?s ?p ?o . }}"
    if hasattr(store, "iter_tsv"):
        for s, p, o in store.iter_tsv(query):
            if o[0] == "<":  # the common cases first: an IRI object,
                yield s[1:-1], p[1:-1], o[1:-1], True, None
                continue
            if o[-1] == '"' and "\\" not in o:  # a plain string (a tag)
                yield s[1:-1], p[1:-1], o[1:-1], False, None
                continue
            v, kind, dt = parse_term(o)
            yield s[1:-1], p[1:-1], typed_value(v, kind, dt), kind == "uri", dt
        return
    if hasattr(store, "select"):
        for b in store.select(query):
            o = b["o"]
            v, dt = o["value"], o.get("datatype")
            if dt and o["type"] == "literal":
                if dt.endswith(("integer", "int")):
                    v = int(v)
                elif dt.endswith(("double", "float", "decimal")):
                    v = float(v)
            yield b["s"]["value"], b["p"]["value"], v, o["type"] == "uri", dt
        return
    rows = store.query(f"SELECT ?s ?p ?o (isIRI(?o) AS ?iri) (DATATYPE(?o) AS ?dt) WHERE {{ VALUES ?s {{ {values} }} ?s ?p ?o . }}")
    for row in rows:
        is_iri = getattr(row, "iri", False)
        is_iri = is_iri if isinstance(is_iri, bool) else str(is_iri).lower() in ("true", "1")
        yield str(row.s), str(row.p), row.o, is_iri, getattr(row, "dt", None)


def _ts(conn):
    """The history functions for this connection: `timeseries` (Postgres),
    unless the connection brings its own, as single-node's SQLite one does
    (baler.single.history). Same names, same signatures, same answers."""
    return getattr(conn, "history", timeseries)


def _history_facts(ts_conn, point_uris: list[str]):
    """(latest sample, first sample time, latest unit/label) per point with
    history, for build_records."""
    hist = _ts(ts_conn)
    latest_many = read_latest_many if hist is timeseries else hist.read_latest_many
    latest = latest_many(ts_conn, point_uris) if ts_conn is not None and point_uris else {}
    first = read_first_ts_many(ts_conn, list(latest)) if latest else {}
    labels = hist.read_point_labels(ts_conn, list(latest)) if latest else {}
    return latest, first, labels


NO_UNIT = TD_NS + "noUnit"  # a person said this point has no unit: none from its history rows either (a unit
                            # tag written since, by any path, still wins)


def _graph_records(store, uris: list[str]) -> tuple[dict[str, dict], dict[str, list[str]], dict[str, object], set[str]]:
    """build_records' graph half: every entity's stored tags, typed; plus
    its classes, any stored siteRef, and the points said to have no unit (NO_UNIT)."""
    recs: dict[str, dict] = {}
    classes: dict[str, list[str]] = {}
    stored_site: dict[str, object] = {}  # a siteRef tag (Haystack imports), used when the graph has none
    units: dict[str, dict[str, str]] = {}
    tzs: dict[str, dict[str, str]] = {}
    dicts: dict[str, dict[str, str]] = {}  # entity -> tag -> nested Dict node
    orders: dict[str, dict[str, list[str]]] = {}  # entity -> Ref-list tag -> stored ids in order
    no_unit: set[str] = set()
    for s, p, o, is_iri, dt in _triples_of(store, uris):
        rec = recs.setdefault(s, {})
        if p == NO_UNIT:
            no_unit.add(s)
        elif p.startswith(HUNIT_NS):
            units.setdefault(s, {})[p[len(HUNIT_NS):]] = str(o)
        elif p.startswith(HTZ_NS):
            tzs.setdefault(s, {})[p[len(HTZ_NS):]] = str(o)
        elif p.startswith(HORDER_NS):
            orders.setdefault(s, {})[p[len(HORDER_NS):]] = str(o).split(" ")
        elif p.startswith(HAYSTACK_NS) and is_iri and str(o).startswith(DICT_NS):
            dicts.setdefault(s, {})[p[len(HAYSTACK_NS):]] = str(o)
        elif p == HAYSTACK_NS + "hasTag":
            rec[str(o)] = oh.MARKER
        elif p.startswith(HAYSTACK_NS) and not is_iri:
            tag = p[len(HAYSTACK_NS):]
            if tag == "siteRef":
                stored_site[s] = _literal(o, dt)
            if tag not in _RECOMPUTED_TAGS:
                val = _literal(o, dt)
                if tag in rec and isinstance(val, oh.Ref):
                    # a Ref list is stored one triple per Ref
                    prev = rec[tag]
                    rec[tag] = (prev if isinstance(prev, list) else [prev]) + [val]
                else:
                    rec[tag] = val
            elif tag == "unit":
                rec["unit"] = str(_literal(o))
        elif p == RDF_TYPE:
            o = str(o)
            if not o.startswith(TD_NS):
                classes.setdefault(s, []).append(o)
        elif p == BRICK_NS + "isPointOf":
            rec["equipRef"] = oh.Ref(uri_to_ref(str(o)))
        elif p in _BRICK_LINK_TAGS and is_iri:
            # Brick containment/feeds, as Ref lists: not standard Haystack
            # tags (clients ignore them), but they let a client - the UI's
            # tree - walk Site > Building > Floor > Zone and feeds through
            # this API instead of querying the graph directly.
            links = rec.setdefault(_BRICK_LINK_TAGS[p], [])
            ref = oh.Ref(uri_to_ref(str(o)))
            if ref not in links:  # the same link stated twice (two writers, two graphs) is one link
                links.append(ref)

    for s, by_tag in units.items():
        for tag, unit in by_tag.items():
            v = recs.get(s, {}).get(tag)
            if isinstance(v, oh.Number):
                recs[s][tag] = oh.Number(v.val, unit)
    for s, by_tag in orders.items():  # Ref lists back in the order they were written  # type: ignore[assignment]
        for tag, ids in by_tag.items():
            v = recs.get(s, {}).get(tag)
            if isinstance(v, list):
                rank = {_literal(i, HAYSTACK_NS + "Ref").id: n for n, i in enumerate(ids)}
                recs[s][tag] = sorted(v, key=lambda r: rank.get(r.id, len(rank)) if isinstance(r, oh.Ref) else len(rank))
    for s, by_tag in tzs.items():  # DateTimes back in their own Haystack timezone
        for tag, name in by_tag.items():
            v = recs.get(s, {}).get(tag)
            if isinstance(v, datetime):
                recs[s][tag] = v.astimezone(oh.haystack_tz(name))
    if dicts:  # nested Dicts, rebuilt from their nodes (recursively)
        nested = build_records(store, None, sorted({n for d in dicts.values() for n in d.values()}), values_only=True)
        for s, by_tag in dicts.items():
            for tag, node in by_tag.items():
                recs.setdefault(s, {})[tag] = nested.get(node, {})
    return recs, classes, stored_site, no_unit


OUTPUT_MARKS = ("notTrusted", "retired", "switchedOff", "sharedBy", "mixedCaution")  # the tags mark_outputs puts on a computed point's record
_COMPUTED = re.compile(r"^urn:point:(?:calc(?:/|~2F)\d+(?:/|~2F)|derived(?:/|~2F))")


def is_computed(uri) -> bool:
    """Whether `uri` (or its ref text) is a computed point's: a calc's output (calc/<n>/..., as single-node's
    calcs.calc_of reads one) or a script's (derived/...). The one test: an ingested point called calciner/temp is
    neither."""
    return bool(_COMPUTED.match(str(uri or "")))


def mark_outputs(ts_conn, recs: dict) -> dict:
    """Each calc output's record with its marks (single-node: history.output_marks, the one place they are
    decided): notTrusted, retired, as Str tags beside curVal. A marked record is a new dict of the same type; the
    others are left as they are (a cached record is shared, read-only)."""
    f = getattr(_ts(ts_conn), "output_marks", None) if ts_conn is not None else None
    if f is None:
        return recs
    calc = [u for u in recs if is_computed(u)]
    if not calc:
        return recs
    for u, m in f(ts_conn, calc).items():
        recs[u] = type(recs[u])({**recs[u], **m})
    return recs


def build_records(store, ts_conn, uris: list[str], values_only: bool = False, marks: bool = True) -> dict[str, dict]:
    """One SPARQL round trip for every triple of every requested entity,
    plus one SQL round trip for the newest sample of every point. Calc outputs carry their marks (mark_outputs)
    unless `marks` is False (the record index, which marks what it serves)."""
    if not uris:
        return {}
    # The site lookup (Oxigraph) and the history lookups (Postgres) don't
    # depend on the triples: they run alongside the main query, not after it.
    side = None
    if not values_only:
        side = ThreadPoolExecutor(max_workers=2)
        sites_f = side.submit(_site_of, store, uris)
        history_f = side.submit(_history_facts, ts_conn, [u for u in uris if _kind_of(u) == "point"])
    try:
        recs, classes, stored_site, no_unit = _graph_records(store, [hisquery._uri(u) for u in uris])
    finally:
        if side is not None:
            side.shutdown(wait=True)
    if values_only:
        return recs
    sites = sites_f.result()
    latest, first, labels = history_f.result()
    # The site a record's tz comes from: its place in the graph, else a stored siteRef (an import, or a
    # record tagged by hand), else - for a point - its equip's, either way (QA tz 12: a controller's
    # equip placed by a siteRef tag, and its points, read in UTC while the site was New_York)
    own_site = {u: sites.get(u) or (ref_to_uri(stored_site[u].id) if isinstance(stored_site.get(u), oh.Ref) else None)  # type: ignore[attr-defined]
                for u in uris}
    via_equip = _equip_sites(store, {ref_to_uri(r["equipRef"].id) for u, r in recs.items()
                                     if not own_site.get(u) and isinstance(r.get("equipRef"), oh.Ref)})
    for u in uris:
        if not own_site.get(u) and isinstance(recs.get(u, {}).get("equipRef"), oh.Ref):
            own_site[u] = via_equip.get(ref_to_uri(recs[u]["equipRef"].id))
    site_tz = _site_tzs(store, {own_site[u] for u in uris if own_site.get(u) and not isinstance(recs.get(u, {}).get("tz"), str)})  # type: ignore[misc]
    out = {}
    for uri in uris:
        if uri not in recs and uri not in latest:
            continue
        rec = recs.get(uri, {})
        kind = _kind_of(uri)
        if kind == "equip" and "site" in rec:
            kind = "site"  # an imported Haystack site lives under urn:equip: but is no equip
        if kind:
            rec[kind] = oh.MARKER
        rec["id"] = oh.Ref(uri_to_ref(uri), str(rec.get("dis") or hisquery._local_name(uri)))
        cls = sorted(classes.get(uri, []), key=lambda c: (not c.startswith(BRICK_NS), c))
        if cls:
            rec["brickClass"] = hisquery._local_name(cls[0])
        if BRICK_NS + "Site" in classes.get(uri, []):
            rec["site"] = oh.MARKER
        if uri in sites:
            rec["siteRef"] = oh.Ref(uri_to_ref(sites[uri]), hisquery._local_name(sites[uri]))
        elif isinstance(stored_site.get(uri), oh.Ref):
            rec["siteRef"] = stored_site[uri]
        elif own_site.get(uri):  # a point under an equip on a site: the point is on it too
            rec["siteRef"] = oh.Ref(uri_to_ref(own_site[uri]))  # type: ignore[arg-type]
        if uri in latest:
            ts, val = latest[uri]
            unit, label = labels.get(uri, (None, None))
            # a unit tag always wins; else the history's own, unless the point was said to have none
            unit = rec.get("unit") or (None if uri in no_unit else unit)
            if label and "dis" not in rec:
                rec["dis"] = label
            if isinstance(val, bool):
                rec["curVal"] = val
                rec.setdefault("kind", "Bool")
            elif isinstance(val, (int, float)):
                rec["curVal"] = oh.Number(float(val), unit)
                rec.setdefault("kind", "Number")
            elif val is not None:
                rec["curVal"] = str(val)
                rec.setdefault("kind", "Str")
            if unit:
                rec["unit"] = unit
            rec["his"] = oh.MARKER
            rec["curStatus"] = "ok"
            rec["mod"] = ts
            # history extent, as Haxall shows it (no hisSize: a count over
            # every row is the scan these probes exist to avoid)
            rec["hisEnd"] = ts
            if uri in first:
                rec["hisStart"] = first[uri]
        # QA C8: a record without its own tz takes its site's, so site, equip and point agree,
        # and the history extent (hisStart, hisEnd) reads in the record's zone, not UTC. As in
        # Haxall: `mod` stays UTC (Folio's convention), and a stored DateTime tag keeps the zone
        # it was written in.
        if not isinstance(rec.get("tz"), str):
            rec["tz"] = site_tz.get(own_site.get(uri) or "", DEFAULT_TZ)
        zone = _zone(rec["tz"])
        if zone is not None:
            for k in ("hisStart", "hisEnd"):
                v = rec.get(k)
                if isinstance(v, datetime) and v.tzinfo is not None:
                    rec[k] = v.astimezone(zone)
        if "spec" not in rec:  # a stored spec (a Haystack 4 import) wins
            spec = best_spec(rec)
            if spec:
                rec["spec"] = oh.Ref(spec)
        out[uri] = rec
    return mark_outputs(ts_conn, out) if marks else out


def best_spec(rec: dict) -> str | None:
    """The most specific ph Xeto spec the record fits (Baler#22): its own
    markers, plus those its Brick class implies (hisquery.xeto_spec_for)."""
    markers = {k for k, v in rec.items() if v is oh.MARKER}
    cls = rec.get("brickClass")
    return hisquery.xeto_spec_for(markers, cls if isinstance(cls, str) else None)


def _equip_sites(store, equips: set[str]) -> dict[str, str]:
    """Each equip's site: its place in the graph, else its stored siteRef tag. For the points under
    an equip that is on a site only by a siteRef tag, which the graph walk doesn't reach."""
    if not equips:
        return {}
    out = _site_of(store, sorted(equips))
    rest = sorted(equips - set(out))
    if rest:
        values = sq.iris(hisquery._uri(u) for u in rest)
        for r in store.query(f"SELECT ?e ?s WHERE {{ VALUES ?e {{ {values} }} ?e {sq.iri(HAYSTACK_NS + 'siteRef')} ?s }}"):
            v = _literal(str(r.s), HAYSTACK_NS + "Ref")
            if isinstance(v, oh.Ref):
                out[str(r.e)] = ref_to_uri(v.id)
    return out


def _site_tzs(store, site_uris: set[str]) -> dict[str, str]:
    """Each site's own tz tag, for the records under it that carry none."""
    if not site_uris:
        return {}
    values = sq.iris(hisquery._uri(u) for u in sorted(site_uris))
    rows = store.query(f"SELECT ?s ?tz WHERE {{ VALUES ?s {{ {values} }} ?s {sq.iri(HAYSTACK_NS + 'tz')} ?tz }}")
    return {str(r.s): str(r.tz) for r in rows}


@functools.lru_cache(maxsize=256)
def _zone(tz: str):
    try:
        return oh.haystack_tz(tz)
    except Exception:  # noqa: BLE001 - an unknown tz name leaves the values as they are
        return None


def _site_of(store, uris: list[str]) -> dict[str, str]:
    """Each entity's Brick Site (hisquery.SITE_MEMBER), in one query."""
    if not uris:
        return {}
    # The sites first (a handful): bound, the path is walked from them, not
    # backwards from every entity - which for 1000 points was 0.5 s of a
    # page even with no Site in the graph at all (Baler#244).
    sites = [str(r.site) for r in store.query(hisquery.PREFIXES + "SELECT DISTINCT ?site WHERE { ?site a brick:Site }")]
    if not sites:
        return {}
    site_values = sq.iris(hisquery._uri(u) for u in sites)
    out: dict[str, str] = {}
    if len(uris) >= _SITE_WALK_MIN:
        # Many entities: walk forward from the sites and keep the wanted ones. Binding both
        # ends tests every site x entity pair: 10.6 s vs 0.3 s for 22,830 entities, and
        # 0.67 vs 0.32 s for 1,000 (30 sites).
        wanted = set(uris)
        rows = store.query(hisquery.PREFIXES + f"SELECT ?e ?site WHERE {{ VALUES ?site {{ {site_values} }} "
                           f"?site {hisquery.SITE_MEMBER} ?e }}")
        for r in rows:
            if str(r.e) in wanted:
                out.setdefault(str(r.e), str(r.site))
        return out
    values = sq.iris(hisquery._uri(u) for u in uris)
    rows = store.query(
        hisquery.PREFIXES
        + f"SELECT ?e ?site WHERE {{ VALUES ?site {{ {site_values} }} VALUES ?e {{ {values} }} "
        f"?site {hisquery.SITE_MEMBER} ?e }}"
    )
    for r in rows:
        out.setdefault(str(r.e), str(r.site))
    return out


_SITE_WALK_MIN = 500  # entities: from here a forward walk from the sites is the cheaper query


def read_first_ts_many(conn, point_uris: list[str]) -> dict[str, datetime]:
    """Each point's oldest sample time: one forward primary-key probe each
    (timeseries.probe_points, which also keeps it cheap on compressed
    chunks)."""
    return {uri: row[0] for uri, row in _ts(conn).probe_points(conn, point_uris, "ts", [], [], newest=False).items()}


# ------------------------------------------------------------ live-tag filters

# Tags build_records derives from point_history, never stored in the graph.
_LIVE_TAGS = {"his", "curVal", "curStatus"}
# Live-filter candidates are built this many at a time while a page fills.
_LIVE_BLOCK = 1000
# "every entity", for a filter whose relaxation constrains nothing (`not his`)
_ANY_ENTITY = hisquery.parse_query("point or equip or site or Site or Building or Floor or Zone").filter


def _live(node) -> bool:
    if isinstance(node, (hisquery.Has, hisquery.Cmp)):
        return node.name in _LIVE_TAGS
    if isinstance(node, hisquery.Not):
        return _live(node.node)
    if isinstance(node, (hisquery.And, hisquery.Or)):
        return _live(node.left) or _live(node.right)
    return False


def _relax(node):
    """A graph-only filter matching a superset of `node` (None: matches
    everything). Live terms, and any `not` over one, become "true" - sound
    because and/or are monotone and `not` only wraps exact subtrees."""
    if not _live(node):
        return node
    if isinstance(node, (hisquery.Has, hisquery.Cmp, hisquery.Not)):
        return None
    left, right = _relax(node.left), _relax(node.right)
    if isinstance(node, hisquery.And):
        if left is None or right is None:
            return right if left is None else left
        return hisquery.And(left, right)
    return None if left is None or right is None else hisquery.Or(left, right)


def _graph_sets(store, node, sets: dict[int, set[str]], scope: Scope = EVERYTHING, strict: bool = False) -> None:
    """The SPARQL answer for each maximal graph-only subtree (path hops
    scoped like any read)."""
    if not _live(node):
        sets[id(node)] = set(hisquery.match_entities(store, node, scope=scope, strict=strict))
    elif isinstance(node, hisquery.Not):
        _graph_sets(store, node.node, sets, scope, strict)
    elif isinstance(node, (hisquery.And, hisquery.Or)):
        _graph_sets(store, node.left, sets, scope, strict)
        _graph_sets(store, node.right, sets, scope, strict)


def _eval_live(node, uri: str, rec: dict, sets: dict[int, set[str]]) -> bool:
    if id(node) in sets:
        return uri in sets[id(node)]
    if isinstance(node, hisquery.Has):
        return rec.get(node.name) is not None
    if isinstance(node, hisquery.Cmp):
        return _cmp_live(rec.get(node.name), node.op, node.value)
    if isinstance(node, hisquery.Not):
        return not _eval_live(node.node, uri, rec, sets)
    if isinstance(node, hisquery.And):
        return _eval_live(node.left, uri, rec, sets) and _eval_live(node.right, uri, rec, sets)
    return _eval_live(node.left, uri, rec, sets) or _eval_live(node.right, uri, rec, sets)


_CMP = {"==": lambda a, b: a == b, "!=": lambda a, b: a != b, "<": lambda a, b: a < b,
        "<=": lambda a, b: a <= b, ">": lambda a, b: a > b, ">=": lambda a, b: a >= b}


def _hs_tz(dt: datetime) -> str | None:
    """A datetime's Haystack timezone name (New_York, UTC), when it has a named zone."""
    key = getattr(dt.tzinfo, "key", None)
    if key:
        return key.rsplit("/", 1)[-1]
    return "UTC" if dt.utcoffset() == timedelta(0) else None


def _value_kind(v):
    """(kind, comparable value, unit or tz) of a record's value, or (None, ..) for kinds a filter
    literal can't name (Marker, Coord, lists, dicts, NA)."""
    if isinstance(v, oh.Number):
        return "number", v.val, v.unit or None
    if isinstance(v, bool):
        return "bool", v, None
    if isinstance(v, str):
        return "str", v, None
    if isinstance(v, oh.Ref):
        return "ref", ref_to_uri(v.id), None
    if isinstance(v, datetime):
        return "datetime", v if v.tzinfo else v.replace(tzinfo=timezone.utc), _hs_tz(v) if v.tzinfo else "UTC"
    if isinstance(v, date):
        return "date", v, None
    if isinstance(v, time):
        return "time", v, None
    if isinstance(v, oh.Uri):
        return "uri", v.val, None
    return None, None, None


def _filter_literal(want):
    """The same for a filter literal (hisquery's parse)."""
    if isinstance(want, hisquery.Num):
        return "number", want.val, want.unit or None
    if isinstance(want, bool):
        return "bool", want, None
    if isinstance(want, str):
        return "str", want, None
    if isinstance(want, hisquery.Ref):
        return "ref", ref_to_uri(want.id), None
    if isinstance(want, hisquery.DateTimeLit):
        return "datetime", datetime.fromisoformat(want.iso), want.tz
    if isinstance(want, hisquery.DateLit):
        return "date", date.fromisoformat(want.text), None
    if isinstance(want, hisquery.TimeLit):
        return "time", time.fromisoformat(want.text), None
    if isinstance(want, hisquery.UriLit):
        return "uri", want.text, None
    raise hisquery.HisQueryError(f"can't compare with {want!r}")


# Kinds a filter may order with < <= > >= (C2). Haxall also orders Bools and Refs; Baler refuses them
# with an error, in memory and in SPARQL alike, rather than answer something nobody meant.
ORDERED_KINDS = {"number", "str", "date", "time", "datetime", "uri"}


def check_comparison(op: str, want) -> None:
    """Raise HisQueryError for a comparison the engine can't evaluate, before any record is looked at:
    an empty answer would read as 'nothing matches'."""
    kind = _filter_literal(want)[0]
    if op not in _CMP:
        raise hisquery.HisQueryError(f"unknown comparison {op!r}")
    if op not in ("==", "!=") and kind not in ORDERED_KINDS:
        raise hisquery.HisQueryError(f"'{op}' can't order {kind}s: only ==, != compare them")


def _cmp_live(have, op: str, want) -> bool:
    """Haystack comparison semantics (Haxall's Filter): never on a missing tag; == needs the same kind
    and value (a Number the same unit too, a DateTime the same instant and, where both have one, the same
    timezone); != is 'has the tag and isn't ==' ; an ordering needs the same kind (a Number the same
    unit; DateTimes by instant), otherwise it is false. Every scalar kind: Number, Str, Bool, Ref, Date,
    Time, DateTime, Uri."""
    if have is None or op not in _CMP:
        return False
    wk, wv, wx = _filter_literal(want)
    hk, hv, hx = _value_kind(have)
    # QA regression 7: a Date against a DateTime compares the DateTime's own date, in its own zone
    # (`mod > 2026-12-20` answered nothing; Haxall answers false across kinds)
    if hk == "datetime" and wk == "date":
        hk, hv, hx = "date", hv.date(), None
    elif hk == "date" and wk == "datetime":
        wk, wv, wx = "date", wv.date(), None
    same = hk == wk and (hk not in ("number", "datetime") or hx == wx or (hk == "datetime" and (hx is None or wx is None)))
    if op == "==":
        return same and hv == wv
    if op == "!=":
        return not (same and hv == wv)
    if hk != wk or (hk == "number" and hx != wx) or hk not in ORDERED_KINDS:
        return False
    return _CMP[op](hv, wv)


# --------------------------------------------------------------------------- backend


class PgAccounts:
    """Who may call, as the scale profile decides it: the gateway has
    already verified the JWT (requests must carry its secret), and users,
    revoked sessions and site scope live in Postgres. Single-node passes
    its own (baler.single.accounts), which verifies the JWT itself."""

    def __init__(self, ts_pool):
        self.ts_pool = ts_pool

    def admit(self, handler) -> bool:
        return gateway_auth.request_came_through_gateway(handler)

    def lookup(self, email: str):
        """(user with needs_second_factor, site ids) or (None, None)."""
        with self.ts_pool.connection() as conn:
            user = auth.get_user_by_email(conn, email)
            if not user:
                return None, None
            # SCRAM is password-only: an account with MFA on (or required by
            # its org) can't sign in this way, or it would skip the second
            # factor (#278). Haystack clients for those accounts use an API key.
            user["needs_second_factor"] = mfa.login_step(conn, user["id"]) != "session"
            return user, auth.user_site_ids(conn, user["id"])

    def session(self, claims: dict | None, op: str) -> Scope | None:
        """The caller's scope, or None when its token was ended by `close`."""
        with self.ts_pool.connection() as conn:
            # A token ended by `close` is refused here at once;
            # the gateway's denylist catches up within 30s.
            if claims and auth.is_revoked(conn, claims.get("jti")):
                return None
            return EVERYTHING if op in _DATA_FREE_OPS else scope_for(conn, claims)

    def revoke(self, claims: dict) -> None:
        with self.ts_pool.connection() as conn:
            auth.revoke_session(conn, claims)

    def get_user(self, user_id: str) -> dict | None:
        with self.ts_pool.connection() as conn:
            return auth.get_user(conn, user_id)


class Backend:
    """Haystack ops over (graph store, history pool). No HTTP in here."""

    def __init__(self, store, ts_pool, max_watches: int = 1000, max_watch_ids: int = 10_000, commander=None,
                 accounts=None):
        self.store = store
        self.ts_pool = ts_pool
        self.accounts = accounts if accounts is not None else PgAccounts(ts_pool)
        # Haystack-strict filters (hisquery._Compiler strict): tags only, as
        # SkySpark/Haxall match them. Off in the scale profile, where read
        # filters also match Brick classes and tag words (Brick-typed data
        # from BACnet has no Haystack markers to match).
        self.strict_filters = os.environ.get("BALER_HAYSTACK_STRICT_FILTERS", "") == "1"
        # single-node sets a records.RecordIndex: reads filter in-memory records instead of SPARQL
        self.records = None
        self.commander = commander if commander is not None else pw.Commander()
        self.watches = WatchRegistry(max_watches, max_watch_ids)
        self.boot = datetime.now(timezone.utc)

    def _conn(self):
        return self.ts_pool.connection()

    def read_filter(self, text: str, limit: int | None, scope: Scope = EVERYTHING) -> list[dict]:
        """Every record the filter matches, at most `limit` (None: all)."""
        return self.read_page(text, limit, scope)[0]

    def read_page(self, text: str, limit: int | None, scope: Scope = EVERYTHING,
                  after: str | None = None) -> tuple[list[dict], str | None]:
        """One page of a filter read: (records, cursor). Records come in id
        (entity URI) order, only those after `after` (a URI; None: from the
        start), at most `limit` (None: all). The cursor is the last URI the
        page covered when more may follow, else None; pass it back as
        `after` for the next page. Keyset paging, so stable under
        concurrent writes: a record that exists for the whole walk is
        returned exactly once, whatever is added or removed meanwhile, and
        every page costs about the same however far into the walk it is
        (Baler#244: one 100k-point grid was 33 MB and 15.9 s)."""
        try:
            q = hisquery.parse_query(text)
        except hisquery.HisQueryError as exc:
            raise OpError(f"filter: {exc}") from exc
        if q.span_text is not None or q.rollup is not None or q.mode != "readAll":
            raise OpError("read takes a plain Haystack filter, not a hisRead/hisRollup expression")
        node = _decode_refs(q.filter)
        if self.records is not None:
            uris = self.records.match(node, scope)
            if uris is not None:
                if after is not None:
                    uris = uris[bisect.bisect_right(uris, after):]
                page = uris if limit is None else uris[:limit]
                recs = self.records.get(page)
                more = limit is not None and len(uris) > limit
                return [recs[u] for u in page if u in recs], (page[-1] if more and page else None)
        live = _live(node)
        with tracer.start_as_current_span("haystack.read.match_entities") as span:
            if not live:
                uris = hisquery.match_entities(self.store, node, scope=scope, strict=self.strict_filters)
            else:
                # `his`/`curVal`/`curStatus` come from point_history, not the
                # graph, so SPARQL alone can't decide them. Candidates from a
                # relaxed filter, then the exact filter: graph-only parts by
                # SPARQL set membership, live tags against the built record.
                relaxed = _relax(node)
                uris = hisquery.match_entities(self.store, relaxed if relaxed is not None else _ANY_ENTITY, scope=scope,
                                               strict=self.strict_filters)
            span.set_attribute("matched", len(uris))
        if after is not None:
            uris = uris[bisect.bisect_right(uris, after):]
        if not live:
            page = uris if limit is None else uris[:limit]
            with self._conn() as conn, tracer.start_as_current_span("haystack.read.build_records") as span:
                span.set_attribute("records", len(page))
                recs = build_records(self.store, conn, page)
            more = limit is not None and len(uris) > limit
            return [recs[u] for u in page if u in recs], (page[-1] if more and page else None)
        sets: dict[int, set[str]] = {}
        _graph_sets(self.store, node, sets, scope, self.strict_filters)
        out: list[dict] = []
        # Candidates in blocks, until the page is full: a selective live
        # filter (`his and curVal > 90`) reads on past one block's worth.
        block = len(uris) if limit is None else max(limit, _LIVE_BLOCK)
        last = None
        with self._conn() as conn:
            for i in range(0, len(uris), block):
                cands = uris[i:i + block]
                recs = build_records(self.store, conn, cands)
                for u in cands:
                    last = u
                    if u in recs and _eval_live(node, u, recs[u], sets):
                        out.append(recs[u])
                        if limit is not None and len(out) >= limit:
                            break
                if limit is not None and len(out) >= limit:
                    break
        return out, (last if last is not None and last != uris[-1] else None)

    def read_ids(self, refs: list[oh.Ref], scope: Scope = EVERYTHING) -> list[dict | None]:
        uris = [ref_to_uri(r.id) for r in refs]
        visible = hisquery.visible_uris(self.store, uris, scope)
        if self.records is not None:
            recs = self.records.get(visible)
        else:
            with self._conn() as conn:
                recs = build_records(self.store, conn, visible)
        return [recs.get(u) for u in uris]  # out-of-scope ids read as missing, never as "forbidden"

    def nav(self, nav_id: str | None, scope: Scope = EVERYTHING) -> list[dict]:
        """site -> equip -> point, like Haxall. Sites are Brick Sites; equips
        that no site reaches are listed at the root beside them."""
        if self.records is not None and (scope is EVERYTHING or not scope.sparql("s")):
            uris = self.records.nav(None if nav_id is None else ref_to_uri(nav_id))
        elif nav_id is None:
            rows = self.store.query(
                hisquery.PREFIXES
                + "SELECT DISTINCT ?s WHERE { { ?s a brick:Site } UNION { ?s ?p ?o . "
                "FILTER(STRSTARTS(STR(?s), \"urn:equip:\")) "
                f"FILTER NOT EXISTS {{ ?site a brick:Site . ?site {hisquery.SITE_MEMBER} ?s }} }} }}"
            )
            uris = hisquery.visible_uris(self.store, sorted({str(r.s) for r in rows}), scope)
        elif list(self.store.query(  # imported Haystack sites live under urn:equip: too
                hisquery.PREFIXES + f"SELECT ?t WHERE {{ {sq.iri(hisquery._uri(ref_to_uri(nav_id)))} a brick:Site . BIND(1 AS ?t) }}")):
            site = sq.iri(hisquery._uri(ref_to_uri(nav_id)))
            rows = self.store.query(
                hisquery.PREFIXES
                + f"SELECT DISTINCT ?e WHERE {{ {site} {hisquery.SITE_MEMBER} ?e . "
                "FILTER(STRSTARTS(STR(?e), \"urn:equip:\")) }"
            )
            uris = hisquery.visible_uris(self.store, sorted({str(r.e) for r in rows}), scope)
        else:
            equip = ref_to_uri(nav_id)
            rows = self.store.query(
                hisquery.PREFIXES
                + f"SELECT DISTINCT ?p WHERE {{ {{ {sq.iri(hisquery._uri(equip))} brick:hasPoint ?p }}"
                f" UNION {{ ?p brick:isPointOf {sq.iri(hisquery._uri(equip))} }} }}"
            )
            uris = hisquery.visible_uris(self.store, sorted({str(r.p) for r in rows}), scope)
        if self.records is not None:
            recs = self.records.get(uris)
        else:
            with self._conn() as conn:
                recs = build_records(self.store, conn, uris)
        out = []
        for u in uris:
            rec = recs.get(u)
            if rec is None:
                continue
            if "equip" in rec or "site" in rec:
                rec = type(rec)({**rec, "navId": uri_to_ref(u)})  # an indexed record is shared
            out.append(rec)
        return out

    def display_name(self, user_id: str | None) -> str:
        """`who` for a write that didn't name one: the user's email (what a
        person reading the priority array recognises), not their id."""
        if not user_id:
            return "baler"
        try:
            user = self.accounts.get_user(user_id)
        except Exception:  # noqa: BLE001 - a lookup failure must not block the write
            user = None
        return user["email"] if user else user_id

    def _writable_point(self, ref: oh.Ref, scope: Scope) -> tuple[str, dict]:
        uri = ref_to_uri(ref.id)
        rec = self.read_ids([ref], scope)[0]
        if rec is None or _kind_of(uri) != "point":
            raise OpError(f"unknown rec: @{ref.id}")
        return uri, rec

    def point_write(self, ref: oh.Ref, level: int, val, who: str, user_sub: str | None,
                    scope: Scope = EVERYTHING, duration_s: float | None = None) -> None:
        """Command the point through the Windrow instance that owns it (see
        point_write.py), then record the level. val None relinquishes.
        Level 17 is the default (BACnet relinquish-default). At level 8 a
        duration makes a timed override, relinquished when it runs out
        (expire_overrides); without one it stays, as in haxall."""
        if not 1 <= level <= 17:
            raise OpError(f"level must be 1-17, got {level}")
        if level == 17 and val is None:
            raise OpError("level 17 (default) can be set but not relinquished")
        if duration_s is not None and level != 8:
            raise OpError("duration only applies to level 8")
        uri, rec = self._writable_point(ref, scope)
        if "writable" not in rec:
            raise OpError(f"@{ref.id} is not writable")
        equip_ref = rec.get("equipRef")
        equip_uri = ref_to_uri(equip_ref.id) if isinstance(equip_ref, oh.Ref) else None
        with self._conn() as conn:
            equip = build_records(self.store, conn, [equip_uri]).get(equip_uri, {}) if equip_uri else {}
        site, instance = equip.get("windrowSite"), equip.get("windrowInstance")
        if not isinstance(site, str) or not isinstance(instance, str):
            raise OpError(f"no command route for @{ref.id}: its Windrow instance runs without --site-id")
        value = _command_value(val)
        try:
            self.commander.point_write(site, instance, uri[len("urn:point:"):], value, level)
        except pw.CommandError as exc:
            raise OpError(str(exc)) from exc
        expires_at = (datetime.now(timezone.utc) + timedelta(seconds=duration_s)
                      if duration_s is not None and value is not None else None)
        with self._conn() as conn:
            pw.record_level(conn, uri, level, value, who, user_sub, expires_at)

    def expire_overrides(self) -> int:
        """Relinquish every timed level-8 override whose duration is up.
        Called on a timer by main(); returns how many ended. A point whose
        site can't be reached right now is retried on the next tick."""
        with self._conn() as conn:
            due = pw.expired(conn, datetime.now(timezone.utc))
        ended = 0
        for uri, level, who in due:
            try:
                self.point_write(oh.Ref(uri_to_ref(uri)), level, None, who, None)
                ended += 1
            except OpError as exc:
                tracer.start_span("haystack.expire_override_failed",
                                  attributes={"point": uri, "error": str(exc)}).end()
        return ended

    def point_write_array(self, ref: oh.Ref, scope: Scope = EVERYTHING) -> oh.Grid:
        uri, _ = self._writable_point(ref, scope)
        with self._conn() as conn:
            stored = pw.levels(conn, uri)
        rows = []
        now = datetime.now(timezone.utc)
        for level in pw.LEVELS:
            row = {"level": oh.Number(level), "levelDis": pw.LEVEL_DIS.get(level, str(level))}
            if level in stored:
                v = stored[level]["val"]
                row["val"] = oh.Number(float(v)) if isinstance(v, (int, float)) and not isinstance(v, bool) else v
                row["valDis"] = str(v)
                row["who"] = stored[level]["who"]
                exp = stored[level].get("expires_at")
                if exp is not None:
                    row["expires"] = oh.Number(max(0.0, (exp - now).total_seconds()), "s")
            rows.append(row)
        return oh.Grid.from_rows(rows, cols=["level", "levelDis", "val", "valDis", "who", "expires"])

    def his_read(self, ref: oh.Ref, range_text: str, scope: Scope = EVERYTHING, as_text: bool = False) -> oh.Grid:
        """`as_text`: the hisRead op, which only encodes the grid; a history
        that can (single-node) then builds the rows as text at encode time
        and leaves `rows` empty."""
        uri = ref_to_uri(ref.id)
        if not scope.allows(uri):
            raise OpError(f"unknown rec: @{ref.id}")
        with self._conn() as conn:
            rec = build_records(self.store, conn, [uri]).get(uri)
            if rec is None:
                raise OpError(f"unknown rec: @{ref.id}")
            raw_tz = rec.get("tz")
            tz: str = raw_tz if isinstance(raw_tz, str) else DEFAULT_TZ
            span = _resolve_range(range_text, tz)
            zone = oh.haystack_tz(tz)
            iana = getattr(zone, "key", None) or "UTC"  # the zone's full name, for a chart of the readings (#473)
            unit = rec["curVal"].unit if isinstance(rec.get("curVal"), oh.Number) else None
            unit = _canonical_unit(unit) if unit else unit  # text rows go out unconverted
            hist = _ts(conn)
            marks = {k: rec[k] for k in OUTPUT_MARKS if isinstance(rec.get(k), str)}  # mark_outputs: in the meta too
            fast = None
            if as_text and hasattr(hist, "his_arrays"):  # single-node: rows as text straight from the decoded arrays
                fast = hist.his_arrays(conn, uri, span.start, span.end, HIS_LIMIT)
            if fast is None:
                history = hist.read_range_many(conn, [uri], span.start, span.end, HIS_LIMIT)
        if fast is not None:
            ts_ms, vals, truncated = fast
            meta = {"id": rec["id"], "hisStart": span.start.astimezone(zone), "hisEnd": span.end.astimezone(zone),
                    "tzName": iana}
            if truncated:
                meta["hisLimit"] = oh.Number(HIS_LIMIT)
            meta.update(marks)
            grid = oh.Grid(meta=meta, cols=[oh.Col("ts"), oh.Col("val")], rows=[])
            # encode_grid splices the rows in, formatted for the response
            grid._rows_text = lambda fmt: hist.his_rows_text(ts_ms, vals, tz, iana, unit, fmt)
            return grid
        rows, truncated = history.get(uri, ([], False))
        out = []
        for ts, val in rows:
            if isinstance(val, (int, float)) and not isinstance(val, bool):
                val = oh.Number(float(val), unit)
            out.append({"ts": ts.astimezone(zone), "val": val})
        meta = {"id": rec["id"], "hisStart": span.start.astimezone(zone), "hisEnd": span.end.astimezone(zone), "tzName": iana}
        if truncated:
            meta["hisLimit"] = oh.Number(HIS_LIMIT)
        meta.update(marks)
        return oh.Grid.from_rows(out, meta=meta, cols=["ts", "val"])

    def his_read_batch(self, refs: list[oh.Ref], range_text: str, tz_name: str | None,
                       scope: Scope = EVERYTHING) -> oh.Grid:
        """Batch hisRead (meta `range`, one `id` row per point): one grid,
        `ts` plus `v0..vN`, each `vN` column carrying its point's id. Like
        haxall, the points must share a timezone unless the request names
        one in meta `tz`."""
        uris = [ref_to_uri(r.id) for r in refs]
        if not uris:
            raise OpError("hisRead batch needs at least one id")
        for r, u in zip(refs, uris):
            if not scope.allows(u):
                raise OpError(f"unknown rec: @{r.id}")
        with self._conn() as conn:
            recs = build_records(self.store, conn, uris)
            missing = [r.id for r, u in zip(refs, uris) if u not in recs]
            if missing:
                raise OpError(f"unknown rec: @{missing[0]}")
            if tz_name is None:
                tzs: set[str] = {str(t) if isinstance(t := recs[u].get("tz"), str) else DEFAULT_TZ for u in uris}
                if len(tzs) > 1:
                    raise OpError("points do not share a timezone; pass tz in the request meta")
                tz_name = tzs.pop()
            span = _resolve_range(range_text, tz_name)
            history = _ts(conn).read_range_many(conn, uris, span.start, span.end, HIS_LIMIT)
        zone = oh.haystack_tz(tz_name)
        by_ts: dict[datetime, dict] = {}
        for i, u in enumerate(uris):
            unit = recs[u]["curVal"].unit if isinstance(recs[u].get("curVal"), oh.Number) else None
            for ts, val in history.get(u, ([], False))[0]:
                if isinstance(val, (int, float)) and not isinstance(val, bool):
                    val = oh.Number(float(val), unit)
                by_ts.setdefault(ts, {"ts": ts.astimezone(zone)})[f"v{i}"] = val
        # each column with its point's marks (mark_outputs), and the grid's meta with every one there is
        marks = [{k: recs[u][k] for k in OUTPUT_MARKS if isinstance(recs[u].get(k), str)} for u in uris]
        cols = [oh.Col("ts")] + [oh.Col(f"v{i}", {"id": recs[u]["id"], **marks[i]}) for i, u in enumerate(uris)]
        meta = {"hisStart": span.start.astimezone(zone), "hisEnd": span.end.astimezone(zone)}
        for k in OUTPUT_MARKS:
            said = sorted({m[k] for m in marks if k in m})
            if said:
                meta[k] = "; ".join(said)
        grid = oh.Grid(meta=meta, cols=cols, rows=[by_ts[t] for t in sorted(by_ts)])
        return grid

    def his_write(self, ref: oh.Ref, rows: list[dict], scope: Scope = EVERYTHING) -> None:
        uri = ref_to_uri(ref.id)
        if not scope.allows(uri):
            raise OpError(f"unknown rec: @{ref.id}")
        if _kind_of(uri) != "point":
            raise OpError(f"hisWrite target is not a point: @{ref.id}")
        if uri.startswith("urn:point:calc/"):
            from baler.single.calcs import written_by

            raise OpError(f"hisWrite @{ref.id}: {written_by(uri)}")
        with self._conn() as conn:
            rec = build_records(self.store, conn, [uri]).get(uri, {})
            cur = rec.get("curVal")
            point_unit = rec.get("unit") or (cur.unit if isinstance(cur, oh.Number) else None)
            batch = []
            kind = rec.get("kind") if isinstance(rec.get("kind"), str) else None
            for row in rows:
                ts, val = row.get("ts"), row.get("val")
                if not isinstance(ts, datetime):
                    raise OpError("hisWrite row missing ts")
                if val is not None and not _his_kind_ok(kind, val):
                    # As haxall does (HisWriteErr): a point's history holds its kind only
                    raise OpError(f"hisWrite: mismatched value type: {type(val).__name__} on a {kind} point")
                unit = val.unit if isinstance(val, oh.Number) else None
                if unit and point_unit and unit != point_unit:
                    # As haxall does: no silent conversion, no mixed units
                    raise OpError(f"unit {unit} doesn't match the point's unit {point_unit}")
                if isinstance(val, oh.Number):
                    val = val.val
                elif val is not None and not isinstance(val, (bool, int, float, str)):
                    val = str(val)
                batch.append((uri, val, ts, unit))
            # one transaction (one commit) for the whole grid, not one per row
            _ts(conn).write_point_values(conn, batch)


def _his_kind_ok(kind: str | None, val) -> bool:
    """Whether a hisWrite value fits the point's `kind` (Number, Bool,
    Str); a point without a kind takes Number, Bool or Str."""
    if kind == "Number":
        return isinstance(val, oh.Number) or (isinstance(val, (int, float)) and not isinstance(val, bool))
    if kind == "Bool":
        return isinstance(val, bool)
    if kind == "Str":
        return isinstance(val, str)
    return isinstance(val, (oh.Number, bool, int, float, str))


def _iana(tz: str) -> str:
    z = oh.haystack_tz(tz)
    return getattr(z, "key", "UTC")


def _resolve_range(range_text: str, tz: str) -> hisquery.Span:
    """Every Haystack hisRead range: `today`, `yesterday`, `{date}`,
    `{date},{date}`, `{dateTime},{dateTime}` and `{dateTime}` (from then until
    now). Dates are whole local days in the point's tz; the end is exclusive."""
    text = range_text.strip().strip('"')
    if not text:  # QA C9: an empty range read as today; say so instead
        raise OpError("range is empty: give today, yesterday, a date, date,date or dateTime,dateTime")
    if "T" in text:
        sep = "," if "," in text else ".."  # QA C9: `a..b` as well as the spec's `a,b`
        try:
            parts = [oh.from_zinc(p.strip()) for p in text.split(sep, 1)]
        except ValueError as exc:
            raise OpError(f"range: {exc}") from exc
        if not all(isinstance(p, datetime) for p in parts):
            raise OpError(f"range: expected dateTime values in {range_text!r}")
        start = parts[0]
        end = parts[1] if len(parts) == 2 else datetime.now(timezone.utc)
        return hisquery.Span(start, end, text)
    try:
        return hisquery.resolve_span(_range_to_span(text), datetime.now(timezone.utc), _iana(tz))
    except hisquery.HisQueryError as exc:
        raise OpError(f"range: {exc}") from exc


def _range_to_span(text: str) -> str:
    """Haystack range syntax -> hisquery's DateSpan syntax.
    `2024-01-01,2024-01-31` -> `2024-01-01..2024-01-31`; named and single
    dates pass straight through."""
    text = text.strip().strip('"')
    if "," in text:
        a, b = (p.strip() for p in text.split(",", 1))
        return f"{a}..{b}"
    return text


# --------------------------------------------------------------------------- watches


class WatchRegistry:
    """Same semantics and bounds as openhay-server's: a watch is ids plus
    the last snapshot sent; a poll returns what changed."""

    def __init__(self, max_watches: int, max_ids: int, default_lease: float = 60.0):
        self.max_watches, self.max_ids, self.default_lease = max_watches, max_ids, default_lease
        self._lock = threading.Lock()
        self._w: dict[str, dict] = {}

    def _purge(self):
        now = _time.monotonic()
        for k in [k for k, w in self._w.items() if w["expires"] <= now]:
            del self._w[k]

    def subscribe(self, watch_id, dis, lease, refs):
        with self._lock:
            self._purge()
            if watch_id is None:
                if len(self._w) >= self.max_watches:
                    raise OpError(f"too many open watches (max {self.max_watches})")
                watch_id = "w-" + oh.random_token(12)
                self._w[watch_id] = {"dis": dis or "watch", "lease": lease or self.default_lease,
                                     "ids": [], "last": {}, "expires": 0}
            w = self._w.get(watch_id)
            if w is None:
                raise OpError(f"unknown watch: {watch_id}")
            if lease:
                w["lease"] = lease
            for r in refs:
                if r.id not in w["ids"]:
                    if len(w["ids"]) >= self.max_ids:
                        raise OpError(f"watch id limit reached (max {self.max_ids})")
                    w["ids"].append(r.id)
            w["expires"] = _time.monotonic() + w["lease"]
            return watch_id, w["lease"]

    def ids(self, watch_id) -> list[oh.Ref]:
        with self._lock:
            self._purge()
            w = self._w.get(watch_id)
            if w is None:
                raise OpError(f"unknown watch: {watch_id}")
            w["expires"] = _time.monotonic() + w["lease"]
            return [oh.Ref(i) for i in w["ids"]]

    def diff(self, watch_id, recs: list[dict], refresh: bool) -> list[dict]:
        with self._lock:
            w = self._w.get(watch_id)
            if w is None:
                return []
            out = []
            for rec in recs:
                key = rec["id"].id
                snap = repr(sorted(rec.items(), key=lambda kv: kv[0]))
                if refresh or w["last"].get(key) != snap:
                    w["last"][key] = snap
                    out.append(rec)
            return out

    def unsubscribe(self, watch_id, refs, close):
        with self._lock:
            if close or not refs:
                self._w.pop(watch_id, None)
            elif watch_id in self._w:
                drop = {r.id for r in refs}
                w = self._w[watch_id]
                w["ids"] = [i for i in w["ids"] if i not in drop]
                for i in drop:
                    w["last"].pop(i, None)


# --------------------------------------------------------------------------- dispatch


def _ref(v) -> oh.Ref:
    if isinstance(v, oh.Ref):
        return v
    if isinstance(v, str):
        return oh.Ref(v.lstrip("@"))
    raise OpError("expected a Ref id")


_SECONDS = {"ms": 0.001, "s": 1, "sec": 1, "min": 60, "h": 3600, "hr": 3600, "day": 86400, "d": 86400}


def _duration_secs(v) -> float:
    """A Haystack duration (`30min`, `1h`) in seconds."""
    if not isinstance(v, oh.Number) or v.unit not in _SECONDS:
        raise OpError("duration must be a Number with a time unit, e.g. 30min")
    return v.val * _SECONDS[v.unit]


def _lease_secs(v) -> float | None:
    if not isinstance(v, oh.Number):
        return None
    mult = {"min": 60, "h": 3600, "hr": 3600, "ms": 0.001}.get(v.unit or "", 1)
    return max(1.0, v.val * mult)


def _command_value(val):
    """Haystack value -> what Windrow's point_write takes. Units are not
    converted: a Number is sent as its bare value."""
    if val is None or isinstance(val, (bool, str)):
        return val
    if isinstance(val, oh.Number):
        return float(val.val)
    if isinstance(val, (int, float)):
        return float(val)
    raise OpError(f"can't command a point with a {type(val).__name__}")


def dispatch(backend: Backend, op: str, req: oh.Grid, scope: Scope = EVERYTHING, caller: dict | None = None) -> oh.Grid:
    row = req.rows[0] if req.rows else {}
    if op == "about":
        now = datetime.now(timezone.utc)
        return oh.Grid.from_rows([{
            "haystackVersion": "4.0", "serverName": "baler", "serverTime": now,
            "serverBootTime": backend.boot, "tz": DEFAULT_TZ, "productName": "Baler",
            "productUri": oh.Uri("https://github.com/jacobnash/baler"), "productVersion": "0.1.0",
            "vendorName": "Baler", "vendorUri": oh.Uri("https://github.com/jacobnash/baler"),
            "moduleName": "baler.haystack_api", "moduleVersion": "0.1.0",
        }])
    if op == "ops":
        # Like haxall: the `op` defs from the namespace (def ^op:about, doc,
        # is, lib, ...), limited to the ops this server actually serves.
        served = {f"op:{n}" for n, _ in OPS} | {"op:pointWrite"}
        limit = _limit(row)
        defs = oh.defs("defs", str(row["filter"]) if row.get("filter") else None)
        rows = [r for r in defs.rows if str(getattr(r.get("def"), "val", "")) in served]
        if limit is not None:
            rows = rows[:limit]
        # QA C7: Haystack 3's ops grid is name and summary, which 3.0 clients (and Grafana's
        # plugin) read; Haystack 4's def columns stay beside them
        rows = [{"name": str(r["def"].val).removeprefix("op:"), "summary": _summary(r.get("doc")), **r} for r in rows]
        return oh.Grid(meta=defs.meta, cols=[oh.Col("name"), oh.Col("summary"), *defs.cols], rows=rows)
    if op == "formats":
        return oh.Grid.from_rows([
            {"mime": "text/zinc", "receive": oh.MARKER, "send": oh.MARKER},
            {"mime": "application/json", "receive": oh.MARKER, "send": oh.MARKER},
            {"mime": "text/trio", "receive": oh.MARKER, "send": oh.MARKER},
            {"mime": "text/csv", "send": oh.MARKER},
        ])
    if op in DEFS_OPS:
        # The standard Haystack 4 namespace (openhay bundles the official
        # defs). Baler's own Brick/PROJ classes aren't defs.
        n = _limit(row)
        try:
            full = oh.defs(op, str(row["filter"]) if row.get("filter") else None)
        except ValueError as exc:
            raise OpError(str(exc)) from exc
        rows = full.rows
        if op == "filetypes":
            # only what this server actually reads/writes (no RDF export yet)
            rows = [r for r in rows if str(getattr(r.get("def"), "val", "")) in _FILETYPES_SERVED]
        meta = dict(full.meta)
        if n is not None and len(rows) > n:
            rows = rows[:n]
            meta.update(incomplete=f"limit of {n} reached", limit=oh.Number(n))
        return oh.Grid(meta=meta, cols=full.cols, rows=rows)
    if op == "read":
        if "filter" in row:
            return _read_filter_grid(backend, row, scope)
        refs = [_ref(r["id"]) for r in req.rows if "id" in r]
        if not refs:
            raise OpError("read requires filter or id")
        return _ids_grid(backend.read_ids(refs, scope))
    if op == "nav":
        nav_id = row.get("navId")
        # a Str per the spec; some clients send the Ref they were handed
        nav_id = nav_id.id if isinstance(nav_id, oh.Ref) else nav_id
        rows = backend.nav(str(nav_id) if nav_id else None, scope)
        if nav_id and not rows and not any(backend.read_ids([oh.Ref(str(nav_id))], scope)):
            raise OpError(f"unknown rec: @{nav_id}")  # QA C9: an unknown navId read as an empty level
        return _rows_grid(rows)
    if op == "hisRead":
        if "range" in req.meta:  # batch: meta range, one id row per point
            rng = req.meta["range"]
            tz = req.meta.get("tz")
            return backend.his_read_batch([_ref(r.get("id")) for r in req.rows],
                                          rng if isinstance(rng, str) else oh.to_zinc(rng),
                                          str(tz) if tz else None, scope)
        rng = row.get("range")
        if rng is None:
            raise OpError("missing range")
        return backend.his_read(_ref(row.get("id")), rng if isinstance(rng, str) else oh.to_zinc(rng), scope,
                                as_text=True)
    if op == "hisWrite":
        if "id" in req.meta:
            backend.his_write(_ref(req.meta.get("id")), req.rows, scope)
            return oh.Grid()
        # batch: ts plus one column per point, each column's meta naming it
        cols = [c for c in req.cols if c.name != "ts" and "id" in c.meta]
        if not cols:
            raise OpError("hisWrite needs meta id, or columns with an id in their meta")
        for c in cols:
            rows = [{"ts": r.get("ts"), "val": r.get(c.name)} for r in req.rows if r.get(c.name) is not None]
            backend.his_write(_ref(c.meta["id"]), rows, scope)
        return oh.Grid()
    if op == "watchSub":
        refs = [_ref(r["id"]) for r in req.rows if "id" in r]
        wid, lease = backend.watches.subscribe(
            str(req.meta["watchId"]) if "watchId" in req.meta else None,
            str(req.meta.get("watchDis") or "watch"), _lease_secs(req.meta.get("lease")), refs)
        rows = backend.watches.diff(wid, [r for r in backend.read_ids(refs, scope) if r], refresh=True)
        g = _rows_grid(rows)
        g.meta = {"watchId": wid, "lease": oh.Number(lease, "s")}
        return g
    if op == "watchPoll":
        wid = str(req.meta.get("watchId") or "")
        refs = backend.watches.ids(wid)
        rows = backend.watches.diff(wid, [r for r in backend.read_ids(refs, scope) if r], "refresh" in req.meta)
        g = _rows_grid(rows)
        g.meta = {"watchId": wid}
        return g
    if op == "watchUnsub":
        backend.watches.unsubscribe(str(req.meta.get("watchId") or ""),
                                    [_ref(r["id"]) for r in req.rows if "id" in r], "close" in req.meta)
        return oh.Grid()
    if op == "close":
        # Haystack: close the session and invalidate its bearer token.
        if caller:
            backend.accounts.revoke(caller)
        return oh.Grid()
    if op == "pointWrite":
        ref = _ref(row.get("id"))
        level = row.get("level")

        def refuse(why: str):
            # a malformed write is still a write attempt: the backend may audit it (single-node, QA writes 6)
            hook = getattr(backend, "point_write_refused", None)
            if hook is not None:
                hook(ref, level, row.get("val"), why, caller)
            return OpError(why)

        if not isinstance(level, oh.Number):
            # id alone reads the array. Anything that writes (a val, null included, a who, a duration)
            # with no level is a dropped field: Haxall 4.0.6 answers it as a read and writes nothing,
            # so the client thinks it wrote (QA R3)
            given = sorted({c.name for c in req.cols} & {"val", "who", "duration", "level"})
            if given:
                raise refuse(f"level required: pointWrite with {', '.join(given)} writes at a level (1-17); "
                             "send id alone to read the priority array")
            return backend.point_write_array(ref, scope)
        user_sub = (caller or {}).get("sub")
        raw_who = row.get("who")
        who: str = raw_who if isinstance(raw_who, str) else backend.display_name(user_sub)
        duration = row.get("duration")
        extra = {"caller": caller} if getattr(backend, "takes_caller", False) else {}  # single-node's guard rails
        if level.val != int(level.val) or not 1 <= level.val <= 17:  # QA writes 7: 8.5 was read as 8
            raise refuse(f"level is a whole number 1-17, not {oh.to_zinc(level)}")
        # a null val relinquishes the level, as the spec says and every client does; a grid with no val
        # column at all is a dropped field, not a relinquish
        if not any(c.name == "val" for c in req.cols):
            raise refuse("pointWrite needs a val column: the value to write, or null to relinquish the level")
        backend.point_write(ref, int(level.val), row.get("val"), who, user_sub, scope,
                            duration_s=_duration_secs(duration) if duration is not None else None, **extra)
        return oh.Grid()
    if op == "invokeAction":
        # Answered (not a 404) so a client gets an error grid it can show.
        raise OpError(INVOKE_ACTION_UNSUPPORTED)
    raise OpError(f"unknown op: {op}")


def _summary(doc) -> str:
    """A def's doc to its first sentence, one line."""
    text = " ".join(str(doc or "").split())
    end = text.find(". ")
    return text[: end + 1] if end >= 0 else text


def _limit(row: dict) -> int | None:
    """A request's `limit`: absent, or a whole number above zero (QA C9: `limit=abc` was ignored)."""
    v = row.get("limit")
    if v is None:
        return None
    if not isinstance(v, oh.Number) or v.val != int(v.val) or v.val < 1:
        raise OpError(f"limit must be a whole number above zero, not {oh.to_zinc(v) if not isinstance(v, str) else repr(v)}")
    return int(v.val)


def _read_filter_grid(backend: Backend, row: dict, scope: Scope) -> oh.Grid:
    """read by filter, a page at a time (Baler#244). `limit` is the spec's
    own; without one the server's READ_LIMIT applies (0: none), so a read
    of a large graph answers in bounded time and size instead of building
    every record. A page that stops short of the end says so in its meta:
    `incomplete` (why), `limit`, and `after`, the last id it covered, which
    the client passes back as `after` (a Baler extension, ignored by
    servers that don't page) for the next page. A read that fits in one
    page - any read of a graph under READ_LIMIT records - has no extra meta
    and is exactly what it always was."""
    default = getattr(backend, "read_limit", READ_LIMIT)  # single-node: 0, every match, as Haxall/SkySpark
    limit = _limit(row) or default or None
    after_v = row.get("after")
    if after_v is not None and not isinstance(after_v, (oh.Ref, str)):
        raise OpError("after must be the Ref a previous page's meta handed out")
    after = ref_to_uri(after_v.id if isinstance(after_v, oh.Ref) else str(after_v)) if after_v is not None else None
    rows, cursor = backend.read_page(str(row["filter"]), limit, scope, after)
    grid = _rows_grid(rows)
    if cursor is not None:
        grid.meta = {"incomplete": f"limit of {limit} reached; pass after to read on", "limit": oh.Number(limit),
                     "after": oh.Ref(uri_to_ref(cursor))}
    return grid


_MARKER_HAYSON = {"_kind": "marker"}


def _hayson(v):
    """oh.to_hayson(v), with the kinds records are made of (strings,
    markers, Refs, finite Numbers, lists of them) built inline: its
    isinstance chain was ~0.4 s of encoding 10k points (Baler#244).
    Anything else goes to oh.to_hayson itself."""
    t = type(v)
    if t is str or t is bool or v is None:
        return v
    if v is oh.MARKER:
        return _MARKER_HAYSON
    if t is oh.Ref:
        return {"_kind": "ref", "val": v.id} if v.dis is None else {"_kind": "ref", "val": v.id, "dis": v.dis}
    if t is oh.Number:
        f = float(v.val)
        if math.isfinite(f):  # NaN and INF are Hayson strings: oh.to_hayson's job
            val = int(f) if f.is_integer() and abs(f) < 2**53 else f
            return {"_kind": "number", "val": val, "unit": v.unit} if v.unit else val
    if t is list:
        return [_hayson(x) for x in v]
    return oh.to_hayson(v)


def encode_grid(grid: oh.Grid, fmt: str) -> str:
    """oh.encode_grid(grid, fmt), the same text: the grid as Hayson, then
    openhay's native codec to `fmt`. Rows are converted with _hayson."""
    native = getattr(oh, "_native", None)
    if native is None:
        return oh.encode_grid(grid, fmt)
    rows_text = getattr(grid, "_rows_text", None)  # a hisRead whose rows are built as text (single-node)
    pre = None
    if rows_text is not None:
        if fmt == "zinc" and (text := rows_text("zinc")) is not None:
            head = native.convert(_empty_with_cols(grid), "zinc", "hayson").rstrip("\n")
            return head + "\n" + text + "\n" if text else head + "\n"
        pre = rows_text("json")
    indexed = bool(grid.rows) and not any(c.meta for c in grid.cols) and all(hasattr(r, "hayson") for r in grid.rows)
    if pre is None and indexed and fmt == "zinc":  # indexed records: their zinc cells are cached
        names = [c.name for c in grid.cols]
        head = native.convert(_empty_with_cols(grid), "zinc", "hayson").rstrip("\n")
        lines = []
        for r in grid.rows:
            cells = r.zinc_cells()
            lines.append(",".join([cells.get(n, "") for n in names]))
        return head + "\n" + "\n".join(lines) + "\n"
    if pre is None and indexed:
        from baler.single.records import canonical_hayson

        canonical_hayson(grid.rows)
        pre = ",".join(r.hayson() for r in grid.rows)  # indexed records: their canonical Hayson is cached
    if pre is not None:
        names = ",".join(json.dumps({"name": c.name}, ensure_ascii=False) for c in grid.cols)  # type: ignore[assignment]
        meta = json.dumps({"ver": "3.0", **{k: oh.to_hayson(x) for k, x in grid.meta.items()}}, ensure_ascii=False)
        doc = '{"_kind":"grid","meta":' + meta + ',"cols":[' + names + '],"rows":[' + pre + "]}"  # type: ignore[operator]
        if fmt in ("json", "hayson"):
            # rows already canonical Hayson (cached records, or hisRead rows): no re-encode
            return doc
        return _keeping_units(doc, fmt, native)
    cols = []
    for c in grid.cols:
        col: dict = {"name": c.name}
        if c.meta:
            col["meta"] = {k: oh.to_hayson(x) for k, x in c.meta.items()}
        cols.append(col)
    doc = {"_kind": "grid", "meta": {"ver": "3.0", **{k: oh.to_hayson(x) for k, x in grid.meta.items()}}, "cols": cols,
           "rows": [{k: _hayson(x) for k, x in r.items() if x is not None} for r in grid.rows]}
    return _keeping_units(json.dumps(doc, ensure_ascii=False), fmt, native)


STREAM_ROWS = 5000  # a grid of indexed records at least this long goes out in pieces
_STREAM_BATCH = int(os.environ.get("BALER_STREAM_BATCH") or 2000)


def encode_grid_stream(grid: oh.Grid, fmt: str):
    """The same text as encode_grid, as an iterator of pieces, for a long grid
    of indexed records in zinc or Hayson: each piece is built from the records'
    cached cells, a batch at a time, so a full read of 100k records doesn't
    hold the whole response (and a copy of it as bytes) in memory at once.
    None for anything else, which encode_grid sends whole."""
    native = getattr(oh, "_native", None)
    rows = grid.rows
    if (native is None or fmt not in ("zinc", "json", "hayson") or len(rows) < STREAM_ROWS
            or getattr(grid, "_rows_text", None) is not None or any(c.meta for c in grid.cols)
            or not all(hasattr(r, "hayson") for r in rows)):
        return None
    return _stream_zinc(grid, native) if fmt == "zinc" else _stream_hayson(grid)


def _stream_zinc(grid, native):
    names = [c.name for c in grid.cols]
    yield native.convert(_empty_with_cols(grid), "zinc", "hayson").rstrip("\n") + "\n"
    rows = grid.rows
    for i in range(0, len(rows), _STREAM_BATCH):
        lines = []
        for r in rows[i:i + _STREAM_BATCH]:
            cells = r.zinc_cells()
            lines.append(",".join([cells.get(n, "") for n in names]))
        yield "\n".join(lines) + "\n"


def _stream_hayson(grid):
    from baler.single.records import canonical_hayson

    names = ",".join(json.dumps({"name": c.name}, ensure_ascii=False) for c in grid.cols)
    meta = json.dumps({"ver": "3.0", **{k: oh.to_hayson(x) for k, x in grid.meta.items()}}, ensure_ascii=False)
    yield '{"_kind":"grid","meta":' + meta + ',"cols":[' + names + '],"rows":['
    rows = grid.rows
    for i in range(0, len(rows), _STREAM_BATCH):
        batch = rows[i:i + _STREAM_BATCH]
        canonical_hayson(batch)
        yield ("," if i else "") + ",".join(r.hayson() for r in batch)
    yield "]}"


_UNIT_RE = re.compile(r'"unit": ?("(?:[^"\\]|\\.)*")')


@functools.lru_cache(maxsize=1024)
def _canonical_unit(unit: str) -> str:
    """openhay's spelling of `unit` (fahrenheit -> °F); one it doesn't know, as given."""
    try:
        out = json.loads(oh._native.convert(json.dumps(
            {"_kind": "grid", "meta": {"ver": "3.0"}, "cols": [{"name": "v"}],
             "rows": [{"v": {"_kind": "number", "unit": unit, "val": 1.0}}]}), "hayson", "hayson"))
        v = out["rows"][0]["v"]
        return v.get("unit") or unit if isinstance(v, dict) else unit
    except Exception:  # noqa: BLE001
        return unit


@functools.lru_cache(maxsize=1024)
def _unit_known(unit: str) -> bool:
    """Whether openhay's codec keeps `unit`: it drops any unit outside the
    Haystack unit database (ft³/h, _) without a word."""
    try:
        oh._native.hayson_value_to_zinc(json.dumps({"_kind": "number", "unit": unit, "val": 1.0}))
    except Exception:  # noqa: BLE001
        return False
    return True


def _keeping_units(doc: str, fmt: str, native) -> str:
    """native.convert(doc, fmt, "hayson"), except that a Number whose unit
    openhay doesn't know keeps it (Hayson and zinc) instead of losing it.
    Units it does know still come out canonical (fahrenheit -> °F)."""
    out = native.convert(doc, fmt, "hayson")
    if fmt not in ("hayson", "zinc") or '"unit"' not in doc:
        return out
    if all(_unit_known(json.loads(u)) for u in set(_UNIT_RE.findall(doc))):
        return out
    from baler.single.records import _zinc_cell

    src = json.loads(doc)
    names = [c["name"] for c in src.get("cols", [])]

    def odd(v):
        return isinstance(v, dict) and v.get("_kind") == "number" and isinstance(v.get("unit"), str) \
            and not _unit_known(v["unit"])

    if fmt == "hayson":
        conv = json.loads(out)
        for a, b in zip(src.get("rows", []), conv.get("rows", [])):
            for k, v in a.items():
                if odd(v):
                    b[k] = v
        return json.dumps(conv, ensure_ascii=False)
    head = native.convert(json.dumps({**src, "rows": []}, ensure_ascii=False), "zinc", "hayson").rstrip("\n")
    lines = [",".join("" if r.get(n) is None else _zinc_cell(json.dumps(r[n], ensure_ascii=False)) for n in names)
             for r in src.get("rows", [])]
    return head + "\n" + "\n".join(lines) + "\n" if lines else head + "\n"


def _empty_with_cols(grid: oh.Grid) -> str:
    """The grid's meta and columns, no rows, as Hayson text."""
    names = ",".join(json.dumps({"name": c.name}, ensure_ascii=False) for c in grid.cols)
    meta = json.dumps({"ver": "3.0", **{k: oh.to_hayson(x) for k, x in grid.meta.items()}}, ensure_ascii=False)
    return '{"_kind":"grid","meta":' + meta + ',"cols":[' + names + '],"rows":[]}'


def _rows_grid(rows: list[dict]) -> oh.Grid:
    if not rows:
        return oh.Grid(cols=[oh.Col("empty")])
    if all(hasattr(r, "hayson") for r in rows):  # indexed records (single-node): keep them, and their cached Hayson
        seen: dict[str, None] = {}
        for r in rows:
            for k in r:
                seen.setdefault(k)
        return oh.Grid(meta={}, cols=[oh.Col(c) for c in seen], rows=list(rows))
    return oh.Grid.from_rows(rows)


def _ids_grid(rows: list[dict | None]) -> oh.Grid:
    """Missing ids come back as all-null rows, per spec."""
    if all(r is None for r in rows):
        return oh.Grid.from_rows([{} for _ in rows], cols=["id"])
    return oh.Grid.from_rows([r or {} for r in rows])


def err_grid(msg: str) -> oh.Grid:
    return oh.Grid(meta={"err": oh.MARKER, "dis": msg, "errTrace": msg}, cols=[oh.Col("empty")])


# --------------------------------------------------------------------------- SCRAM


def _hello_user(header: str) -> str | None:
    """The username a HELLO names, so a throttled account is held at the first step."""
    scheme, params = oh.parse_auth_header(header)
    if scheme != "HELLO":
        return None
    try:
        return oh.b64url_decode(params.get("username", "")).decode("utf-8")
    except ValueError:
        return None


MUST_CHANGE = "this password must be changed first: sign in to Baler in a browser and choose a new one"


class ScramLogin:
    """HELLO / SCRAM against the existing users table. Handshake state lives
    in-process for two minutes; the issued authToken is a normal session JWT
    that the gateway verifies on later requests."""

    TTL = 120.0

    def __init__(self, ts_pool, accounts=None):
        self.ts_pool = ts_pool
        self.accounts = accounts if accounts is not None else PgAccounts(ts_pool)
        self._lock = threading.Lock()
        self._hs: dict[str, dict] = {}

    @staticmethod
    def credentials_from_hash(stored_hash: str) -> oh.ScramCredentials:
        salt_hex, dk_hex = stored_hash.split("$")
        return oh.ScramCredentials.from_salted_password(
            bytes.fromhex(dk_hex), bytes.fromhex(salt_hex), auth._PBKDF2_ITERATIONS)

    @staticmethod
    def decoy_credentials(email: str) -> oh.ScramCredentials:
        """What a name that can't sign in here is answered with (#610): the shape of a real account's, a password
        nobody has, and a salt that is that name's own every time, as a real account's is. Keyed with the signing
        secret, so it can't be recomputed outside, and from the name as an account is looked up by it, so no
        spelling of a name shows which kind it is. No PBKDF2 run: naming made-up accounts must not cost 600k rounds."""
        name = f"haystack sign-in salt:{auth.normalize_email(email)}".encode()
        salt = hmac.new(auth._jwt_secret().encode(), name, "sha256").digest()[:16]
        return oh.ScramCredentials.from_salted_password(os.urandom(32), salt, auth._PBKDF2_ITERATIONS)

    def _lookup(self, email: str):
        return self.accounts.lookup(email)

    def _failed(self, email: str, ip: str | None) -> None:
        hook = getattr(self.accounts, "login_failed", None)
        if hook is not None:
            hook(email, ip, "Haystack SCRAM")

    def handle(self, scheme: str, params: dict, ip: str | None = None) -> tuple[int, dict, dict | None]:
        """Returns (status, response headers, user-if-logged-in)."""
        now = _time.monotonic()
        with self._lock:
            for k in [k for k, h in self._hs.items() if now - h["at"] > self.TTL]:
                del self._hs[k]
        if scheme == "HELLO":
            try:
                email = oh.b64url_decode(params.get("username", "")).decode("utf-8")
            except ValueError:  # bad base64url or UTF-8 (UnicodeDecodeError is a ValueError)
                return 400, {}, None
            user, sites = self._lookup(email)
            # an unknown user's handshake looks identical and fails only at the proof (no user enumeration)
            creds = self.credentials_from_hash(user["password_hash"]) if user else self.decoy_credentials(email)
            token = oh.random_token(18)
            with self._lock:
                self._hs[token] = {"email": email, "user": user, "sites": sites, "creds": creds,
                                   "state": None, "at": now}
            return 401, {"WWW-Authenticate": f"SCRAM handshakeToken={token}, hash=SHA-256"}, None
        if scheme == "SCRAM":
            token = params.get("handshakeToken", "")
            try:
                data = oh.b64url_decode(params.get("data", "")).decode("utf-8")
            except ValueError:  # bad base64url or UTF-8 (UnicodeDecodeError is a ValueError)
                return 401, {}, None
            with self._lock:
                h = self._hs.get(token)
            if h is None:
                return 401, {}, None
            if h["state"] is None:
                try:
                    if oh.ScramServer.username(data) != h["email"]:
                        raise oh.AuthError("username changed mid-handshake")
                    state, server_first = oh.ScramServer.start(data, h["creds"])
                except oh.AuthError:
                    with self._lock:
                        self._hs.pop(token, None)
                    return 401, {}, None
                h["state"] = state
                return 401, {"WWW-Authenticate":
                             f"SCRAM handshakeToken={token}, hash=SHA-256, data={oh.b64url(server_first.encode())}"}, None
            with self._lock:
                self._hs.pop(token, None)
            try:
                server_final = h["state"].finish(data, h["creds"])
            except oh.AuthError:
                self._failed(h["email"], ip)
                return 403, {}, None
            if h["user"] is None or h["user"].get("needs_second_factor"):
                self._failed(h["email"], ip)
                return 403, {}, None
            if h["user"].get("must_change"):  # said only here, past the proof: whoever reads it has the password
                self.accounts.must_change_refused(h["email"], ip, "Haystack SCRAM")
                return 403, {"X-Haystack-Error": MUST_CHANGE}, None
            ok = getattr(self.accounts, "login_ok", None)
            if ok is not None:
                ok(h["email"], ip, "Haystack SCRAM")
            jwt = auth.issue_session_token(h["user"], h["sites"])
            return 200, {"Authentication-Info": f"authToken={jwt}, data={oh.b64url(server_final.encode())}"}, h["user"]
        return 401, {"WWW-Authenticate": "SCRAM hash=SHA-256"}, None


# --------------------------------------------------------------------------- HTTP


def make_handler(backend: Backend, login: ScramLogin | None):
    class HaystackHandler(BaseAPIHandler):
        TRACER = tracer
        ALLOWED_HEADERS = "Content-Type, Authorization, Accept"

        def do_GET(self):
            path = urlsplit(self.path).path
            if path in ("/openapi.yaml", "/api/openapi.yaml"):
                self.serve_openapi_spec("haystack.openapi", SPEC_PATH)
                return
            self._handle()

        def do_POST(self):
            self._handle()

        def _send(self, status: int, body: bytes = b"", ctype: str | None = None, headers: dict | None = None):
            body, enc = maybe_gzip(self, body, ctype)  # QA C6
            self.send_response(status)
            for k, v in {**(headers or {}), **enc}.items():
                self.send_header(k, v)
            if ctype:
                self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def _send_err(self, status: int, msg: str, headers: dict | None = None):
            """A refusal before the op runs (401, 404, 413, 415, 429, a bad Content-Length) as an
            error grid in the format the caller asked for (QA C9), at its HTTP status; CSV and trio,
            which have no grid meta, and an Accept this server can't produce get the plain text."""
            headers = {**(headers or {}), "X-Haystack-Error": _header_text(msg)}
            accept = self.headers.get("Accept")
            fmt = negotiate(accept)
            if fmt in (None, "csv", "trio"):
                self._send(status, f"{msg}\n".encode(), "text/plain; charset=utf-8", headers)
            else:
                self._send(status, oh.encode_grid(err_grid(msg), fmt).encode("utf-8"), f"{oh.mime(fmt)}; charset=utf-8", headers)

        def _send_pieces(self, pieces, ctype: str, headers: dict, span):
            """A long response, written as it's encoded. No Content-Length: the
            body ends when the connection closes (Connection: close, under HTTP/1.1 too).
            Gzipped as it goes when the caller takes gzip (QA C6)."""
            gz = wants_gzip(self)
            self.send_response(200)
            for k, v in headers.items():
                self.send_header(k, v)
            self.send_header("Content-Type", ctype)
            self.send_header("Vary", "Accept-Encoding")
            if gz:
                self.send_header("Content-Encoding", "gzip")
            self.send_header("Connection", "close")
            self.end_headers()
            n = 0
            for b in gzip_pieces(pieces) if gz else (p.encode("utf-8") for p in pieces):
                n += len(b)
                self.wfile.write(b)
            self.close_connection = True
            span.set_attribute("bytes", n)
            span.set_attribute("streamed", True)

        def _handle(self):
            parts = [p for p in urlsplit(self.path).path.split("/") if p]
            if len(parts) not in (2, 3) or parts[0] != "api":
                self._send_err(404, "not found: Haystack ops are at /api/<op>")
                return
            op = parts[-1]
            with tracer.start_as_current_span(f"haystack.{op}") as span:
                hold = getattr(backend.accounts, "hold", None)  # single-node's throttle (QA A2); nginx's elsewhere
                if hold is not None:
                    wait = hold(self, _hello_user(self.headers.get("Authorization", "")))
                    if wait > 0:
                        secs = max(1, math.ceil(wait))
                        why = getattr(self, "held_because", "") or "too many failed attempts"
                        self._send_err(429, f"{why}: try again in {secs} s", {"Retry-After": str(secs)})
                        return
                if not backend.accounts.admit(self):
                    why = (getattr(self, "refused_because", None)  # single-node: an expired API key says so
                           or getattr(backend.accounts, "refusal", "request did not come through the gateway"))
                    # WWW-Authenticate: what a 401 must say (RFC 9110); HELLO starts Haystack's SCRAM login
                    self._send_err(401, why, {"WWW-Authenticate": "HELLO, Bearer"} if login is not None
                                   else {"WWW-Authenticate": "Bearer"})
                    return
                extra = {}
                scheme, params = oh.parse_auth_header(self.headers.get("Authorization", ""))
                if scheme in ("HELLO", "SCRAM"):
                    if login is None:
                        self._send_err(401, "SCRAM login is disabled", {"WWW-Authenticate": "Bearer"})
                        return
                    ip_of = getattr(backend.accounts, "ip_of", None)
                    status, extra, _user = login.handle(scheme, params,
                                                        ip_of(self) if ip_of else self.client_address[0])
                    span.set_attribute("auth.step", scheme)
                    if "X-Haystack-Error" in extra:  # why the right password isn't enough
                        self._send_err(status, extra["X-Haystack-Error"])
                        return
                    if status != 200:
                        self._send(status, b"", headers=extra)
                        return
                if op not in {n for n, _ in OPS} | {"pointWrite", "invokeAction"}:
                    self._send_err(404, f"unknown op: {op}")
                    return
                text = (self.headers.get("Content-Length") or "0").strip()
                if not text.isdigit():  # int("abc") dropped the connection; read(-1) waited for the client to close
                    self._send_err(400, "Content-Length isn't a whole number of bytes")
                    return
                length = int(text)
                if length > MAX_REQUEST_BODY:
                    self.close_connection = True
                    self._send_err(413, f"the request body is too large (at most {MAX_REQUEST_BODY // 1_000_000} MB)")
                    return
                raw = self.rfile.read(length) if length else b""
                ctype = (self.headers.get("Content-Type") or "").lower().strip()
                if self.command == "POST" and raw.strip() and ctype and not ctype.startswith(_BODY_MIMES):
                    self._send_err(415, f"can't read a {ctype.split(';')[0]} body; send text/zinc, application/json "
                                        "or text/trio")
                    return
                body = ""
                req_fmt = None
                req = oh.Grid()  # a body that doesn't parse leaves none: the error grid's headers still need one
                try:
                    try:
                        body = raw.decode("utf-8")
                    except UnicodeDecodeError:
                        raise ValueError("the request body isn't UTF-8 text") from None
                    if self.command == "POST" and body.strip():
                        req_fmt = ("trio" if ctype.startswith("text/trio")
                                   else "zinc" if ctype.startswith(("text/zinc", "text/plain")) else None)
                        if ctype.startswith(("application/json", "application/vnd.haystack")) and not body.lstrip().startswith("{"):
                            raise ValueError("a JSON request body is a grid: {\"_kind\": \"grid\", \"meta\": ..., \"cols\": ..., \"rows\": ...}")
                        req = oh.decode_grid(body, req_fmt)
                        req_fmt = req_fmt or oh.sniff(body)
                    else:
                        q = dict(parse_qsl(urlsplit(self.path).query, keep_blank_values=True))
                        row = {}
                        for k, v in q.items():
                            try:
                                row[k] = oh.from_zinc(v)
                            except ValueError:
                                row[k] = v
                        req = oh.Grid.from_rows([row]) if row else oh.Grid()
                    claims = claims_from_header(self.headers.get("Authorization"))
                    caller_scope = backend.accounts.session(claims, op)
                    if caller_scope is None:
                        self._send_err(401, "session closed", {"WWW-Authenticate": "Bearer"})
                        return
                    if claims and op in WRITE_OPS:  # who and where from, for the write audit (QA writes 6)
                        ip_of = getattr(backend.accounts, "ip_of", None)
                        claims = {**claims, "_ip": ip_of(self) if ip_of else self.client_address[0], "_via": "haystack"}
                    grid = dispatch(backend, op, req, caller_scope, claims)
                except OpError as exc:
                    span.set_attribute("error", str(exc))
                    grid = err_grid(str(exc))
                except ValueError as exc:
                    span.set_attribute("error", str(exc))
                    grid = err_grid(f"bad request: {exc}")
                except Exception as exc:  # noqa: BLE001 - an error grid, not a dropped connection
                    if getattr(exc, "refused", False):  # not the caller's to do (single history.Refused): said so
                        span.set_attribute("error", str(exc))
                        grid = err_grid(str(exc))
                    else:
                        traceback.print_exc()
                        span.set_attribute("error", repr(exc))
                        grid = err_grid(f"internal error: {type(exc).__name__}: {exc}")
                flavor = req_fmt if req_fmt in ("json3", "hayson") else "hayson"
                accept = self.headers.get("Accept")
                fmt = negotiate(accept, flavor)
                if fmt is None:
                    self._send(406, f"can't produce {accept}; try text/zinc or application/json "
                                    "(its v=3 or v=4)\n".encode(),
                               "text/plain; charset=utf-8", {"X-Haystack-Error": _header_text(f"can't produce {accept}")})
                    return
                if (grid.meta or {}).get("err") is not None:
                    # QA C4: zinc and JSON carry an error grid (HTTP 200, as the Haystack spec has it). CSV and
                    # trio have no grid meta, so the error read as an empty answer: those get an HTTP error and
                    # the message as plain text. Every format names the error in X-Haystack-Error too.
                    dis = str(grid.meta.get("dis") or "error")
                    extra = {**extra, "X-Haystack-Error": _header_text(dis)}
                    span.set_attribute("error", dis)
                    if fmt in ("csv", "trio"):
                        self._send(500 if dis.startswith("internal error") else 400, f"error: {dis}\n".encode(),
                                   "text/plain; charset=utf-8", extra)
                        return
                pieces = encode_grid_stream(grid, fmt)
                if pieces is not None:
                    self._send_pieces(pieces, f"{oh.mime(fmt)}; charset=utf-8",
                                      {**extra, **paging_headers(op, req, grid)}, span)
                    return
                try:
                    with tracer.start_as_current_span("haystack.encode") as enc:
                        out = encode_grid(grid, fmt).encode("utf-8")
                        enc.set_attribute("bytes", len(out))
                except ValueError as exc:
                    # One unencodable value must not drop the connection
                    # (a client sees a reset, not an error): say what failed.
                    span.set_attribute("error", f"encode: {exc}")
                    out = oh.encode_grid(err_grid(f"could not encode the response: {exc}"), fmt).encode("utf-8")
                self._send(200, out, f"{oh.mime(fmt)}; charset=utf-8", {**extra, **paging_headers(op, req, grid)})

    return HaystackHandler


def paging_headers(op: str, req: oh.Grid, grid: oh.Grid) -> dict[str, str]:
    """The grid's paging meta again as HTTP headers (#280), for a client
    that hands its caller only the rows (openhay's and phable's `read`):
    a proxy, a log or a `curl -i` still shows the read was cut short.
    `X-Baler-Incomplete` whenever the grid says it is; for a read page,
    `X-Baler-After`, `X-Baler-Limit` and a `Link: <?...>; rel="next"` (RFC
    8288, relative to the request's own path) that GETs the next page."""
    meta = grid.meta or {}
    incomplete = meta.get("incomplete")
    if incomplete is None:
        return {}
    headers = {"X-Baler-Incomplete": _header_text(str(incomplete) if incomplete is not oh.MARKER else "incomplete")}
    after, limit = meta.get("after"), meta.get("limit")
    if op == "read" and isinstance(after, oh.Ref):
        headers["X-Baler-After"] = "@" + after.id
        row = req.rows[0] if req.rows else {}
        query = {"filter": str(row.get("filter", ""))}
        if isinstance(row.get("limit"), oh.Number):
            query["limit"] = str(int(row["limit"].val))
        if isinstance(limit, oh.Number):
            headers["X-Baler-Limit"] = str(int(limit.val))
        query["after"] = "@" + after.id
        headers["Link"] = f'<?{urlencode(query, quote_via=quote)}>; rel="next"'
    return headers


def _header_text(text: str) -> str:
    """An HTTP header value: one line of latin-1."""
    return " ".join(text.split()).encode("latin-1", "replace").decode("latin-1")


# The Equipment page's first reads (ui/app.js), run once before the API
# listens (baler.warmup): on nash-srv the first `point` read after a deploy
# took 3 s against 0.9 s warm.
WARM_FILTERS = ("point", "equip", "Site or Building or Floor or Zone")


def main() -> None:
    from baler.remote_store import RemoteStore

    parser = argparse.ArgumentParser()
    parser.add_argument("--host", default="0.0.0.0")
    parser.add_argument("--port", type=int, default=8008)
    args = parser.parse_args()

    tracing.init_tracing("baler-haystack-api")
    ts_pool = connect_pool(statement_timeout=timeseries.GATEWAY_STATEMENT_TIMEOUT)
    with ts_pool.connection() as conn:
        # Idempotent; also guarantees sites.topic_prefixes exists for
        # scope_for even if auth_api hasn't started yet.
        auth.ensure_schema(conn)
        pw.ensure_schema(conn)
    backend = Backend(RemoteStore(), ts_pool)
    login = ScramLogin(ts_pool, backend.accounts) if os.environ.get("BALER_JWT_SECRET") else None

    def warm():
        hisquery.warm_caches()
        for text in WARM_FILTERS:  # a first page each, as the UI asks for them
            encode_grid(_rows_grid(backend.read_filter(text, READ_LIMIT or None)), "hayson")

    warmup.run("haystack reads", warm)

    def expire_loop():
        while True:
            _time.sleep(5)
            try:
                backend.expire_overrides()
            except Exception as exc:  # noqa: BLE001 - never let the timer die
                print(f"expire_overrides: {exc}")

    threading.Thread(target=expire_loop, name="expire-overrides", daemon=True).start()
    server = ThreadingHTTPServer((args.host, args.port), make_handler(backend, login))
    print(f"Haystack API listening on {args.host}:{args.port} (/api/{{project}}/{{op}})")
    server.serve_forever()


if __name__ == "__main__":
    main()
