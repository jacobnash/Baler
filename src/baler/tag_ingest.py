"""
The tag path (Baler#233): tags and equip messages, off the readings path.

Tags used to be handled inline in mqtt_listener's on_message: 3+ Oxigraph
round trips and a classification per message, so a tags storm (every
point's tags, retained, on each Windrow or listener restart) held every
reading queued behind it, and the scale ladder's graph phase ran at
150-1,400 tags/s.

Now a listener worker only queues a tag message into its current batch:
it commits with the batch's readings, inside the batch's reading-feed row
(reading_feed.append_from_stage), and is acknowledged after that commit like
a reading. One `tag_ingest` process per listener (mqtt_listener's
supervisor starts it) reads the feed as a consumer of its own, in commit
order, and applies each poll's tags to the graph with apply(): one
INSERT DATA for every tag of every message, one SPARQL update per link
direction, two reads and one write for the classification of the lot.

So a tags storm costs the readings path a few JSON values per batch, and
the graph catches up on its own clock; how far behind it is reads off the
feed like any consumer's lag (/ops/status, the ladder). It's at least once:
a redelivered batch reapplies tags, and every effect here is idempotent.
"""

from __future__ import annotations

import functools
import json
import os
import time
from functools import lru_cache

from rdflib import Literal, URIRef

from baler import heartbeat, mapping, reading_feed, tracing
from baler import sparql_terms as sq
from baler.ingest import (
    haystack_ref_to_equip_uri,
    tag_triples,
    topic_prefix_to_equip_uri,
    topic_to_point_uri,
)
from baler.store import BRICK, HAYSTACK

tracer = tracing.get_tracer(__name__)

CONSUMER = "tag_ingest"
# Only one tag_ingest drains the feed at a time, whatever runs it (a second
# listener container, say): the others wait on this session lock.
DRAIN_LOCK_KEY = 243_233_001


@lru_cache(maxsize=2)
def _rules(path: str):
    return mapping.load_rules(path)


def kind(topic: str) -> str | None:
    """'equip' (BACnet/Modbus connection equip), 'haystack_equip',
    'point' tags, or None for a topic that isn't a tags message."""
    if not topic.endswith("/tags"):
        return None
    if topic.endswith("/equip/tags"):
        return "equip"
    if "/equip/" in topic:
        return "haystack_equip"
    return "point"


def is_tags(topic: str) -> bool:
    return topic.endswith("/tags")


# A point's equipRef -> brick:isPointOf/hasPoint, for every point in VALUES
# whose equip rec has landed (the batched ingest.link_equip_ref).
_LINK_POINTS = """
PREFIX haystack: <urn:baler:haystack#>
PREFIX brick: <https://brickschema.org/schema/Brick#>
INSERT {{ ?p brick:isPointOf ?e . ?e brick:hasPoint ?p }}
WHERE {{
    VALUES ?p {{ {values} }}
    ?p haystack:equipRef ?ref .
    BIND(IRI(CONCAT("urn:equip:haystack:", STR(?ref))) AS ?e)
    FILTER EXISTS {{ ?e ?any ?thing }}
}}"""

# The other direction: points whose tags landed before their equip rec.
# Inline handling only ever linked from the point side, so a point that
# arrived first stayed unlinked until it was re-tagged; with tags applied
# by a separate process, in commit order across several listener workers,
# either order is normal.
_LINK_EQUIPS = """
PREFIX haystack: <urn:baler:haystack#>
PREFIX brick: <https://brickschema.org/schema/Brick#>
INSERT {{ ?p brick:isPointOf ?e . ?e brick:hasPoint ?p }}
WHERE {{
    VALUES (?e ?ref) {{ {values} }}
    ?p haystack:equipRef ?ref .
    FILTER(STRSTARTS(STR(?p), {own}))
}}"""


# The controller behind a connection's equip (Windrow#24): Windrow publishes
# these on {prefix}/equip/tags at start and again whenever a rediscovery
# finds them changed. Unlike every other tag they say what is there *now*,
# so a new value replaces the old one instead of adding to it - otherwise a
# swapped controller leaves the equip with two serial numbers and no way to
# tell which is current. An envelope without them changes nothing.
INVENTORY_TAGS = (
    "bacnetDeviceInstance", "bacnetDeviceName", "bacnetVendorName", "bacnetVendorId", "bacnetModelName",
    "bacnetFirmwareRevision", "bacnetApplicationSoftwareVersion", "bacnetSerialNumber", "bacnetLocation",
    # The equip's command route (which Windrow answers for it) is replaced the same way: when the equip
    # moves to another Windrow (a sidecar replaced by the one single-node runs, a renamed instance), a
    # second windrowInstance would leave commands going to the old one.
    "windrowSite", "windrowInstance",
)

# Where a record's commands go, and which device site a Site is (tag_ingest._SiteGuard.mine): a site's device
# sets them only through its own connection's {prefix}/equip/tags, never on a record it names by Haystack id.
ROUTE_TAGS = ("windrowSite", "windrowInstance")

_REPLACE = """
DELETE {{ ?s ?p ?o }}
WHERE {{
    VALUES (?s ?p) {{ {values} }}
    ?s ?p ?o .
}}"""


_SITE_MEMBER = "(<https://brickschema.org/schema/Brick#hasPart>|^<https://brickschema.org/schema/Brick#feeds>|<https://brickschema.org/schema/Brick#hasPoint>)"


class _SiteGuard:
    """Whether a record a site's device names is on another Site (item 8a, part 6).

    `site` is the device's own topic prefix (`fbf/site-a/`): its account's site (`windrow@site-a`), from the
    broker, never from the message. Which Site records are that device's (`mine`):
      - the Site whose Haystack id is the site's name (`urn:equip:haystack:site-a`);
      - a Site tagged `windrowSite` with the name (set it on an imported Site whose id is something else). A
        site's device can't write that tag on a record it names by id (ROUTE_TAGS are left out of its
        messages), so only an admin, an import or an install-wide publisher can;
      - a Site holding equipment of the device's own connections (`urn:equip:fbf/site-a/...`, mapped there).
    Which Sites a target - the equipment of an `.../equip/<id>/tags` topic, an equipRef's equipment, a
    siteRef's site - is on (`on`): a Site reaching it through the links access follows (access.MEMBER: hasPart,
    ^feeds, hasPoint; a Site is on itself). Equipment linked to a Site is that Site's, points or not.
    A target on one or more Sites, none of them the device's, is outside. A target on no Site (unknown,
    unplaced), or anything on an install with at most one Site, is in. What a device publishes (its points,
    tags, a siteRef text) never puts an id on a Site, so it can't claim another site's id ahead of it; only
    a graph link does (the record editor, a mapping, an import). Every query is read only."""

    def __init__(self, store, site: str):
        self.store, self.site = store, site
        self.name = site.rstrip("/").rsplit("/", 1)[-1]  # fbf/site-a/ -> site-a
        self._sites: int | None = None
        self._mine: set | None = None
        self._memo: dict = {}

    def _select(self, q: str) -> list:
        return list(self.store.select(q))

    def _is_site(self, uris) -> set:
        uris = [u for u in uris if sq.is_iri(u)]
        if not uris:
            return set()
        rows = self._select(f"SELECT ?s WHERE {{ VALUES ?s {{ {sq.iris(uris)} }} ?s a {sq.iri(BRICK.Site)} }}")
        return {r["s"]["value"] for r in rows}

    def mine(self) -> set:
        if self._mine is None:
            site = sq.iri(BRICK.Site)
            rows = self._select(
                f"SELECT DISTINCT ?g WHERE {{ ?g a {site} . {{ ?g {sq.iri(HAYSTACK.windrowSite)} ?w . "
                f"FILTER(STR(?w) = {sq.lit(self.name)}) }} UNION {{ ?g {_SITE_MEMBER}+ ?m . "
                f"FILTER(STRSTARTS(STR(?m), {sq.lit('urn:equip:' + self.site)})) }} }}")
            self._mine = {r["g"]["value"] for r in rows} | self._is_site([str(haystack_ref_to_equip_uri(self.name))])
        return self._mine

    def on(self, uri: str) -> set:
        t = sq.iri(uri)
        rows = self._select(f"SELECT DISTINCT ?g WHERE {{ ?g a {sq.iri(BRICK.Site)} . ?g {_SITE_MEMBER}* {t} }}")
        return {r["g"]["value"] for r in rows}

    def outside(self, uri: str) -> bool:
        if uri not in self._memo:
            self._memo[uri] = self._outside(uri)
        return self._memo[uri]

    def _outside(self, uri: str) -> bool:
        if not sq.is_iri(uri):
            return False  # not a name any record can have: it reaches nothing
        if self._sites is None:
            rows = self._select(f"SELECT (COUNT(DISTINCT ?s) AS ?n) WHERE {{ ?s a {sq.iri(BRICK.Site)} }}")
            self._sites = int(rows[0]["n"]["value"]) if rows else 0
        if self._sites <= 1:
            return False  # no other site to reach
        on = self.on(uri)
        return bool(on) and not (on & self.mine())


def _ref_uris(text: str, site: bool) -> list[str]:
    """What a ref's text names: an equipRef as _LINK_POINTS links it (urn:equip:haystack:<its text>), a siteRef
    as that or as a URI it spells."""
    from baler.haystack_api import ref_to_uri

    out = [str(haystack_ref_to_equip_uri(text))]
    if site and ref_to_uri(text).startswith("urn:"):
        out.append(ref_to_uri(text))
    return out


def _ref_targets(tags: dict) -> list[str]:
    """The records a message's equipRef and siteRef name, as the graph would resolve them."""
    out: list[str] = []
    for tag in ("equipRef", "siteRef"):
        if tags.get(tag) is None:
            continue
        for _s, _p, o in tag_triples(URIRef("urn:baler:check"), {tag: tags[tag]}):
            out.extend(_ref_uris(str(o), site=tag == "siteRef"))
    return out


def apply(store, msgs, log=print, site: str | None = None) -> dict:
    """Apply tag messages - (topic, value, ts) each, `value` the envelope's
    JSON text - to the graph, as handling them one by one in order would.
    Malformed ones are logged, counted and skipped. Returns counts.

    `site`: the publisher's own topic prefix (`fbf/site-a/`) when the broker
    says a site's device account sent these (baler.single.mqtt). A message
    whose equipment id, equipRef or siteRef is outside that site
    (_SiteGuard) is refused whole and counted as `refused`. None: an
    install-wide publisher, as before."""
    with tracer.start_as_current_span("tag_ingest.apply") as span:
        triples: list = []
        points: set[URIRef] = set()
        equips: dict[URIRef, str] = {}  # haystack equip uri -> its ref
        classify: dict = {}
        inventory: dict = {}  # (equip uri, tag) -> its triples, the batch's last message winning
        bad = refused = 0
        guard = _SiteGuard(store, site) if site else None
        for topic, value, _ts in msgs:
            k = kind(topic)
            try:
                data = json.loads(value)
                if not isinstance(data, dict):
                    raise TypeError(f"expected a JSON object, got {type(data).__name__}")
                inv: dict = {}
                stripped: list = []
                if guard is not None and k in ("haystack_equip", "point"):
                    # a command route (writes._route) and a Site's tie to a device site (_SiteGuard.mine): never a
                    # site device's to set on a record named by id; its connection's equip/tags sets them
                    stripped = [t for t in ROUTE_TAGS if t in data]
                    data = {t: v for t, v in data.items() if t not in ROUTE_TAGS}
                if k == "equip":
                    prefix = topic[: -len("/equip/tags")]
                    uri = topic_prefix_to_equip_uri(prefix)
                    tags = data.get("tags", {})
                    labels = data.get("points", [])
                    if not isinstance(tags, dict):
                        raise TypeError(f"tags must be a JSON object, got {type(tags).__name__}")
                    for tag in INVENTORY_TAGS:
                        if tag in tags:
                            inv[(uri, tag)] = tag_triples(uri, {tag: tags[tag]})
                    new = tag_triples(uri, {t: v for t, v in tags.items() if t not in INVENTORY_TAGS})
                    for label in labels:
                        p = topic_to_point_uri(f"{prefix}/{label}")
                        new += [(uri, BRICK.hasPoint, p), (p, BRICK.isPointOf, uri)]
                    rules = _rules(mapping.EQUIP_RULES_PATH)
                elif k == "haystack_equip":
                    ref = topic[: -len("/tags")].rsplit("/equip/", 1)[1]
                    uri = haystack_ref_to_equip_uri(ref)
                    new = tag_triples(uri, data)
                    rules = _rules(mapping.EQUIP_RULES_PATH)
                elif k == "point":
                    uri = topic_to_point_uri(topic[: -len("/tags")])
                    new = tag_triples(uri, data)
                    rules = _rules(mapping.DEFAULT_RULES_PATH)
                else:
                    continue
                # An id or tag name from the topic or payload that can't be written as SPARQL
                # makes the message malformed: refused here, before any of it is used, rather
                # than failing the whole batch's write (or reaching past its own record).
                sq.iri(uri)
                sq.triples(new)
                sq.triples(t for ts in inv.values() for t in ts)
                if guard is not None:
                    named = _ref_targets(tags if k == "equip" else data)
                    if k == "haystack_equip":
                        named.insert(0, str(uri))
                    out = next((u for u in named if guard.outside(u)), None)
            except (json.JSONDecodeError, TypeError, ValueError, AttributeError) as exc:
                bad += 1
                log(f"malformed tags payload on {topic}: {exc!r}")
                continue
            if guard is not None and out is not None:
                refused += 1
                log(f"refused tags on {topic}: {out} is outside the publisher's site ({site})")
                continue
            if stripped:
                refused += 1
                log(f"refused tags on {topic}: {', '.join(stripped)} left out (a device sets them on its "
                    f"connection's equip/tags only)")
            inventory.update(inv)
            if k == "haystack_equip":
                equips[uri] = ref
            elif k == "point":
                points.add(uri)
            classify[uri] = rules
            triples.extend(new)
        span.set_attribute("messages", len(msgs))
        if inventory:
            store.update(_REPLACE.format(values=sq.rows((uri, HAYSTACK[tag]) for uri, tag in inventory)))
            for new in inventory.values():
                triples.extend(new)
        span.set_attribute("triples", len(triples))
        store.add_many(triples)
        if points:
            store.update(_LINK_POINTS.format(values=sq.iris(points)))
        if equips:
            # a site's device's equip rec takes in its own site's points only: another site's point that named
            # this id before the equip existed doesn't join it now
            # (an install-wide publisher: every point, as "" starts every string)
            store.update(_LINK_EQUIPS.format(own=sq.lit("urn:point:" + site if site else ""), values=sq.rows(
                row for e, r in equips.items() for row in ((e, Literal(r)), (e, Literal(r, datatype=HAYSTACK.Ref))))))
        classified = mapping.classify_on_ingest_many(store, classify) if classify else {}
        return {"messages": len(msgs), "bad": bad, "refused": refused, "points": len(points), "equips": len(classify) - len(points),
                "triples": len(triples), "classified": len(classified)}


def _beat(conn, consumer: reading_feed.FeedConsumer, totals: dict) -> None:
    stats = consumer.refresh_lag()
    heartbeat.beat(conn, "mqtt_listener/tags", {**totals, "feed": stats.as_dict(), "pid": os.getpid()})


def run(store, conn, stop=None, max_batches: int = 200, idle_s: float = 0.2, report_every: float = 10.0,
        log=None) -> None:
    """The tag_ingest loop: hold the drain lock, then poll the feed's tags,
    apply them, move the offset - forever, or until `stop` is set. An
    exception (Oxigraph down) propagates: the process exits and the
    supervisor restarts it; the offset hasn't moved, so nothing is lost
    unless it stays down past the feed's retention, and then the pruner
    counts what was missed (missed_readings counts the batches' tags)."""
    log = log or functools.partial(print, flush=True)
    while not conn.execute("SELECT pg_try_advisory_lock(%s)", (DRAIN_LOCK_KEY,)).fetchone()[0]:
        if stop is None:
            time.sleep(5)
        elif stop.wait(5):
            return
    consumer = reading_feed.FeedConsumer(conn, CONSUMER, max_batches=max_batches, log=log, tags_only=True)
    consumer.start()
    totals = {"messages": 0, "bad": 0, "triples": 0, "classified": 0, "polls": 0, "apply_s": 0.0}
    last_report = 0.0
    log(f"tag_ingest: draining the reading feed's tags from seq {consumer.seq}")
    while stop is None or not stop.is_set():
        batches = consumer.poll()
        msgs = [m for b in batches for m in b.tags]
        if msgs:
            t0 = time.perf_counter()
            counts = apply(store, msgs, log=log)
            for k in ("messages", "bad", "triples", "classified"):
                totals[k] += counts[k]
            totals["apply_s"] = round(totals["apply_s"] + time.perf_counter() - t0, 3)
        totals["polls"] += 1
        consumer.commit(batches)
        if time.monotonic() - last_report >= report_every:
            last_report = time.monotonic()
            _beat(conn, consumer, totals)
            log(f"tag_ingest: {totals['messages']} tag messages applied so far, "
                f"{consumer.stats.lag_batches} feed batches behind ({consumer.stats.lag_s:.1f} s)")
        if len(batches) < max_batches:
            time.sleep(idle_s)
