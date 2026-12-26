"""
Hand edits to equip/point records (Baler#19): display name, Brick class,
tags, delete - the operator's fix for a wrong class or a stale tag, which
used to need SPARQL against the graph. Every edit is logged in
`record_edits` (who, when, what changed).

Edits replace a tag outright (old value, unit and timezone go), unlike
ingest's additive tag writes. Structural tags (id, equipRef, siteRef,
curVal, ...) aren't hand-editable: they come from graph links and live
history, and editing a copy would only diverge from the source of truth.
Deleting a record removes it from the graph (its own triples and every
link to it); its history rows stay in point_history.
"""

from __future__ import annotations

import json
import re

from rdflib import RDF, Literal, URIRef

from baler import brick_vocab, schema
from baler import sparql_terms as sq
from baler.ingest import _tag_triples
from baler.store import BRICK, HAYSTACK, HTZ, HUNIT

# Schema (record_edits): baler/migrations/, from 0001 (#194). Change it with a
# new migration there, not here.

# Derived from graph links or live history, or identity: not hand-editable.
RESERVED_TAGS = frozenset({
    "id", "equipRef", "siteRef", "brickClass", "brickHasPart", "brickFeeds", "navId",
    "curVal", "curStatus", "his", "hisStart", "hisEnd", "mod", "writeVal",
})
_TAG_NAME = re.compile(r"[a-z][A-Za-z0-9_]*")
_BRICK_NS = str(BRICK)


def ensure_schema(conn) -> None:
    schema.ensure(conn)


# A record id goes into SPARQL below, so one with '>' or a space could reach beyond
# its record (`~3E` in an API ref decodes to '>'): sparql_terms refuses it.
is_iri = sq.is_iri


def iri(uri) -> str:
    """`uri` if it is safe between < and > in SPARQL, else ValueError."""
    if not is_iri(uri):
        raise ValueError(f"not a record id: {str(uri)[:80]!r}")
    return uri


def exists(store, uri: str) -> bool:
    if not is_iri(uri):
        return False
    return bool(list(store.query(f"SELECT ?p WHERE {{ {sq.iri(uri)} ?p ?o }} LIMIT 1")))


def _check_tag(name) -> str:
    if not isinstance(name, str) or not _TAG_NAME.fullmatch(name):
        raise ValueError(f"bad tag name {name!r}: letters, digits and _, starting lowercase")
    if name in RESERVED_TAGS:
        raise ValueError(f"{name} isn't hand-editable (it comes from the graph's links or live history)")
    return name


def _value_triples(uri: URIRef, tag: str, value) -> list:
    """true = marker; a number; {"val": n, "unit": "°F"}; a string."""
    if value is True:
        return [(uri, HAYSTACK.hasTag, Literal(tag))]
    if isinstance(value, dict) and set(value) <= {"val", "unit"} and isinstance(value.get("val"), (int, float)):
        out = [(uri, HAYSTACK[tag], Literal(float(value["val"])))]
        if value.get("unit"):
            out.append((uri, HUNIT[tag], Literal(str(value["unit"]))))
        return out
    if isinstance(value, bool) or not isinstance(value, (int, float, str)):
        raise TypeError(f"{tag}: a value is true (marker), a number, {{\"val\": n, \"unit\": u}} or a string")
    return [(uri, p, o) for p, o in _tag_triples(tag, float(value) if isinstance(value, int) else value)]


def _remove_tag_sparql(uri: str, tag: str) -> str:
    return (
        f"DELETE WHERE {{ {sq.iri(uri)} {sq.iri(HAYSTACK.hasTag)} {sq.lit(tag)} }} ;\n"
        f"DELETE WHERE {{ {sq.iri(uri)} {sq.iri(HAYSTACK[tag])} ?v }} ;\n"
        f"DELETE WHERE {{ {sq.iri(uri)} {sq.iri(HUNIT[tag])} ?u }} ;\n"
        f"DELETE WHERE {{ {sq.iri(uri)} {sq.iri(HTZ[tag])} ?z }}"
    )


def apply_edit(store, uri: str, body: dict) -> dict:
    """{dis?, brickClass?, set?: {tag: value}, remove?: [tag]} -> what changed.
    Validates everything before writing anything, then writes it as one SPARQL
    update: a failure leaves the record exactly as it was."""
    return apply_edits(store, [(uri, body)])[0]


def apply_edits(store, edits) -> list[dict]:
    """apply_edit for several records at once, all or none: every edit is
    checked and rendered first, then the lot goes to the store as one update
    (one request, one transaction)."""
    plans = [_plan_edit(uri, body) for uri, body in edits]
    if plans:
        store.update(" ;\n".join(text for text, _ in plans))
    return [changed for _, changed in plans]


def check_edits(edits) -> None:
    """apply_edits' checks, nothing written: what a dry run says is what the edit would do."""
    for uri, body in edits:
        _plan_edit(uri, body)


def _plan_edit(uri: str, body: dict) -> tuple[str, dict]:
    """(the SPARQL update for one edit, what it changes). Raises before
    anything is written for an edit that can't be made."""
    iri(uri)
    unknown = set(body) - {"id", "dis", "brickClass", "set", "remove"}
    if unknown:
        raise ValueError(f"unknown fields: {', '.join(sorted(unknown))}")
    sets = body.get("set") or {}
    removes = body.get("remove") or []
    if not isinstance(sets, dict) or not isinstance(removes, list):  # never dict(pairs): its tags would skip checks
        raise TypeError("set is {tag: value}, remove is [tag, ...]")
    sets, removes = dict(sets), list(removes)
    if "dis" in body:
        if not isinstance(body["dis"], str) or not body["dis"].strip():
            raise ValueError("dis must be a non-empty string")
        sets["dis"] = body["dis"].strip()
    for tag in list(sets) + removes:
        _check_tag(tag)
    both = set(sets) & set(removes)
    if both:
        raise ValueError(f"both set and removed: {', '.join(sorted(both))}")
    brick_iri = None
    if body.get("brickClass") is not None:
        canonical = brick_vocab.load().canonical_class(str(body["brickClass"]))
        if not canonical:
            raise ValueError(f"no Brick class named {body['brickClass']!r}")
        brick_iri = BRICK[canonical]
    if not (sets or removes or brick_iri):
        raise ValueError("nothing to change: send dis, brickClass, set and/or remove")

    node = URIRef(uri)
    new_triples = [t for tag, v in sets.items() for t in _value_triples(node, tag, v)]
    updates = [_remove_tag_sparql(uri, tag) for tag in list(sets) + removes]
    if brick_iri is not None:
        updates.append(
            f"DELETE {{ {sq.iri(uri)} a ?t }} WHERE {{ {sq.iri(uri)} a ?t . "
            f"FILTER(STRSTARTS(STR(?t), {sq.lit(_BRICK_NS)})) }}"
        )
        new_triples.append((node, RDF.type, brick_iri))
    if new_triples:  # in the same update as the deletes: a value that can't be written
        # must not leave its old tag already gone
        updates.append(f"INSERT DATA {{ {sq.triples(new_triples)} }}")
    changed: dict = {}
    if sets:
        changed["set"] = sets
    if removes:
        changed["remove"] = removes
    if brick_iri is not None:
        changed["brickClass"] = str(brick_iri)[len(_BRICK_NS):]
    return " ;\n".join(updates), changed


def delete_record(store, uri: str) -> None:
    iri(uri)
    store.update(f"DELETE WHERE {{ {sq.iri(uri)} ?p ?o }} ;\nDELETE WHERE {{ ?s ?p {sq.iri(uri)} }}")


def log_edit(conn, uri: str, action: str, user_sub: str | None, user_email: str | None, detail: dict) -> None:
    conn.execute(
        "INSERT INTO record_edits (entity_uri, action, user_sub, user_email, detail) VALUES (%s, %s, %s, %s, %s)",
        (uri, action, user_sub, user_email, json.dumps(detail, default=str)),
    )


def list_edits(conn, uri: str, limit: int = 50) -> list[dict]:
    rows = conn.execute(
        "SELECT ts, action, user_email, detail FROM record_edits WHERE entity_uri = %s ORDER BY ts DESC LIMIT %s",
        (uri, limit),
    ).fetchall()
    return [{"ts": r[0].isoformat(), "action": r[1], "who": r[2], "detail": r[3]} for r in rows]


_KEY = re.compile(r"[A-Za-z0-9_\-.,~]+(/[A-Za-z0-9_\-.,~]+)*")


def new_uri(kind: str, key) -> str:
    """`equip` + `fbf/hospital-a/ahu-9` -> urn:equip:fbf/hospital-a/ahu-9.
    The key is topic-shaped, like every BACnet/MQTT record's, so site scope
    (topic prefixes) applies to hand-made records the same way."""
    if kind not in ("site", "equip", "point"):
        raise ValueError("kind must be site, equip or point")
    if not isinstance(key, str) or not _KEY.fullmatch(key):
        raise ValueError("key must be a path like fbf/hospital-a/ahu-9 (letters, digits, _ - . , ~ and /)")
    return f"urn:{kind}:{key}"


def create_record(store, kind: str, uri: str, body: dict, link_to: str | None = None) -> dict:
    """A new site, equip or point (Baler#24). `link_to` is, for a point, its equip
    (required); for an equip, an optional parent it's part of (its site, or a
    bigger equip); a site has none. A site is a brick:Site, as import makes one. The caller
    checks scope and that neither already exists / link_to does."""
    iri(uri)
    if link_to is not None:
        iri(link_to)
    tags = body.get("tags") or {}
    if not isinstance(tags, dict):  # never dict(pairs): its tags would skip the callers' checks
        raise TypeError("tags is {tag: value}")
    tags = dict(tags)
    dis = body.get("dis")
    if not isinstance(dis, str) or not dis.strip():
        raise ValueError("dis (display name) is required")
    if kind == "point" and not link_to:
        raise ValueError("a point needs its equip (equip: the equip's id)")
    node = URIRef(uri)
    triples: list = [(node, HAYSTACK.hasTag, Literal(kind)), (node, HAYSTACK.dis, Literal(dis.strip()))]
    for tag, value in tags.items():
        _check_tag(tag)
        if tag == "dis":
            raise ValueError("set dis with the dis field, not as a tag")
        triples.extend(_value_triples(node, tag, value))
    if body.get("brickClass"):
        canonical = brick_vocab.load().canonical_class(str(body["brickClass"]))
        if not canonical:
            raise ValueError(f"no Brick class named {body['brickClass']!r}")
        triples.append((node, RDF.type, BRICK[canonical]))
    if kind == "site":
        triples.append((node, RDF.type, BRICK.Site))
    if link_to and kind == "point":
        triples += [(node, BRICK.isPointOf, URIRef(link_to)), (URIRef(link_to), BRICK.hasPoint, node)]
    elif link_to:
        triples.append((URIRef(link_to), BRICK.hasPart, node))
    store.add_many(triples)
    return {"id": uri, "kind": kind, "dis": dis.strip(), "link": link_to}
