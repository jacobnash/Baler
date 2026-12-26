"""Every record in memory, as Haxall's folio keeps them: a read filters
dicts instead of compiling SPARQL and rebuilding each match from its
triples.

The graph stays the durable store and the SPARQL surface; this is a cache
of `haystack_api.build_records` over every entity, so a record here is
exactly what the uncached path returns. Kept in step two ways:

- a graph write: LocalStore logs the entities the write names; the next read
  re-builds those records and every record holding a Ref to one of them (a
  record's computed tags - siteRef, a Ref's dis - come from what it points
  at). A write that names no entity (an ontology load, a migration) or an
  index that fell behind LocalStore's change log rebuilds everything.
  Readers wait on the index lock while it updates and then see the new
  answer; nothing reads a half-updated index.
- a history write marks just its points dirty (curVal, his, hisEnd...); the
  next read rebuilds those records alone.

`match` answers None for what it doesn't model (Xeto specs, date, time,
dateTime and Uri literals, a site-scoped caller); the backend then takes the
SPARQL path. Each record also caches its Hayson text, so a JSON response is
mostly concatenation (haystack_api.encode_grid).
"""
from __future__ import annotations

import bisect
import json
import re
import threading
import time
from collections import OrderedDict

import openhay as oh

from baler import haystack_api as ha
from baler import hisquery
from baler import sparql_terms as sq
from baler.single import history

_LIVE_STATUS = re.compile(r"name='cur(Status|Err)'")  # a filter naming them: judged as read (point_status)


class CachedRec(dict):
    """A record as the index holds it, with its Hayson text cached. Shared
    by every reader, so read-only: change a copy (`type(rec)({**rec, ...})`)."""

    __slots__ = ("hay", "zinc")

    def __init__(self, *a, **kw):
        super().__init__(*a, **kw)
        self.hay = None
        self.zinc = None

    def _readonly(self, *a, **kw):
        raise TypeError("an indexed record is shared and read-only; change a copy")

    __setitem__ = __delitem__ = update = setdefault = pop = popitem = clear = __ior__ = _readonly

    def hayson(self) -> str:
        """The record as Hayson text, in openhay's canonical spelling (unit
        names as symbols, times trimmed), so a response can splice it in
        without re-encoding. canonical_hayson fills many at once."""
        if self.hay is None:
            canonical_hayson([self])
        return self.hay

    def zinc_cells(self) -> dict[str, str]:
        """Each tag's value as a zinc cell (a zinc row is these, by column)."""
        if self.zinc is None:
            self.zinc = {k: _zinc_cell(json.dumps(ha._hayson(x), ensure_ascii=False))
                         for k, x in self.items() if x is not None}
        return self.zinc


_ZINC_UNIT = re.compile(r"^[A-Za-z%_/$\u0080-\uffff]+$")


_CANON_BATCH = 2000  # records per native round trip: a 100k-record read in one went from 1.4 to 5.6 GB


def canonical_hayson(recs) -> None:
    """Fill `hay` on every record that lacks it: a native Hayson round trip
    per batch (what encode_grid's convert would do per response), keeping
    units openhay drops (ft³/h)."""
    todo = [r for r in recs if r.hay is None]
    for i in range(0, len(todo), _CANON_BATCH):
        _canonical_batch(todo[i:i + _CANON_BATCH])


def _canonical_batch(todo) -> None:
    raw = [{k: ha._hayson(x) for k, x in r.items() if x is not None} for r in todo]
    doc = json.dumps({"_kind": "grid", "meta": {"ver": "3.0"}, "cols": [{"name": "r"}],
                      "rows": [{"r": {"_kind": "dict", **x}} for x in raw]}, ensure_ascii=False)
    try:
        rows = json.loads(oh._native.convert(doc, "hayson", "hayson"))["rows"]
        canon = [row["r"] for row in rows]
    except Exception:  # noqa: BLE001 - no worse than before: the record as built
        canon = raw
    for r, a, c in zip(todo, raw, canon):
        c.pop("_kind", None)  # the dict wrapper, not a tag (no tag can be named _kind)
        for k, v in a.items():
            if isinstance(v, dict) and v.get("_kind") == "number" and isinstance(v.get("unit"), str) \
                    and not ha._unit_known(v["unit"]):
                c[k] = v
        r.hay = json.dumps(c, ensure_ascii=False)


def _zinc_cell(hay: str) -> str:
    try:
        return oh._native.hayson_value_to_zinc(hay)
    except Exception:  # noqa: BLE001 - it refuses units outside the Haystack database (ft³/h)
        v = json.loads(hay)
        if isinstance(v, dict) and v.get("_kind") == "number" and isinstance(v.get("unit"), str) \
                and _ZINC_UNIT.match(v["unit"]) and isinstance(v.get("val"), (int, float)):
            # zinc's unit grammar takes it; the grid codec would drop it, so spell it here
            return oh._native.hayson_value_to_zinc(json.dumps(v["val"])) + v["unit"]
        text = oh._native.convert('{"_kind":"grid","meta":{"ver":"3.0"},"cols":[{"name":"v"}],"rows":[{"v":'
                                  + hay + "}]}", "zinc", "hayson")
        return text.rstrip("\n").split("\n", 2)[2]


class _Unsupported(Exception):
    pass


def _ref_uris(v) -> list[str]:
    """The URIs a tag value points at: a Ref, or the Refs in a list."""
    if isinstance(v, oh.Ref):
        return [ha.ref_to_uri(v.id)]
    if isinstance(v, list):
        return [ha.ref_to_uri(x.id) for x in v if isinstance(x, oh.Ref)]
    return []


class RecordIndex:
    def __init__(self, store, pool):
        self.store = store
        self.pool = pool
        self.overlay = None  # point_status.Overlay, set by the app: curStatus from the reporting check
        self._lock = threading.Lock()
        self._recs: dict[str, CachedRec] = {}
        self._tags: dict[str, set[str]] = {}
        self._refs: dict[tuple[str, str], set[str]] = {}  # (ref tag, target URI) -> records holding it
        self._strs: dict[tuple[str, str], set[str]] = {}  # (tag, Str value) -> records: `tag == "x"`
        self._referrers: dict[str, set[str]] = {}  # target URI -> records holding a Ref to it
        self._version = 0  # bumped on every change: keys the match cache
        self._matches: OrderedDict = OrderedDict()  # (filter node, version) -> sorted URIs; paging reuses it
        self._order: list[str] = []  # every URI, sorted (read paging is in URI order)
        self._gen = None
        self._dirty: set[str] = set()
        self.rebuilds = 0
        self.incremental = 0
        # where read time goes, for /health: seconds waiting for the lock, refreshing under it
        # (records dirtied by writes), and evaluating filters under it
        self.lock_stats = {"waits": 0, "wait_s": 0.0, "fresh_s": 0.0, "match_s": 0.0}
        history.LISTENERS.append(self._on_history)

    # ------------------------------------------------------------ upkeep
    def _on_history(self, uris) -> None:
        self._dirty.update(uris)

    def _all_uris(self) -> list[str]:
        # every subject, then the entity prefixes in Python: a FILTER in the query costs 13x
        # (1.8 s vs 0.14 s for 22,860 entities)
        rows = self.store.iter_tsv("SELECT DISTINCT ?s WHERE { ?s ?p ?o }")
        return sorted(t[1:-1] for (t,) in rows if t.startswith(("<urn:point:", "<urn:equip:", "<urn:site:")))

    def _fresh(self) -> None:
        """Bring the index up to date; call with the lock held."""
        gen = self.store.generation
        if gen != self._gen and self._gen is not None:
            named = self._named_since(self._gen, gen)
            if named is not None:
                for u in list(named):
                    named |= self._referrers.get(u, set())
                    old = self._recs.get(u)  # what it pointed at may hold the inverse (brickHasPart)
                    if old is not None:
                        named.update(t for k, v in old.items() if k != "id" for t in _ref_uris(v))
                self._dirty |= named
                self._gen = gen
                self.incremental += 1
        if gen != self._gen:
            uris = self._all_uris()
            with self.pool.connection() as conn:
                recs = ha.build_records(self.store, conn, uris, marks=False)
            self._recs = {u: CachedRec(r) for u, r in recs.items()}
            self._order = sorted(self._recs)
            self._tags, self._refs, self._strs, self._referrers = {}, {}, {}, {}
            for u, r in self._recs.items():
                self._index(u, r)
            self._gen = gen
            self._dirty.clear()
            self.rebuilds += 1
            self._version += 1
            self._matches.clear()
            return
        if self._dirty:
            self._version += 1
            self._matches.clear()
            dirty = list(self._dirty)
            self._dirty.difference_update(dirty)
            live = self._in_graph(dirty)  # a deleted entity's history outlives it: not a record
            with self.pool.connection() as conn:
                recs = ha.build_records(self.store, conn, [u for u in dirty if u in live], marks=False)
            for u in dirty:
                old = self._recs.get(u)
                if old is not None:
                    self._unindex(u, old)
                new = recs.get(u)
                if new is None:
                    if self._recs.pop(u, None) is not None:
                        i = bisect.bisect_left(self._order, u)
                        if i < len(self._order) and self._order[i] == u:
                            del self._order[i]
                    continue
                if old is None:
                    bisect.insort(self._order, u)
                rec = CachedRec(new)
                self._recs[u] = rec
                self._index(u, rec)

    def _in_graph(self, uris: list[str]) -> set[str]:
        """Which of `uris` are still subjects in the graph."""
        out: set[str] = set()
        for i in range(0, len(uris), 500):
            values = sq.iris(uris[i:i + 500])
            rows = self.store.iter_tsv(f"SELECT DISTINCT ?s WHERE {{ VALUES ?s {{ {values} }} ?s ?p ?o }}")
            out.update(t[1:-1] for (t,) in rows)
        return out

    def _named_since(self, have: int, gen: int) -> set[str] | None:
        """Entities named by the writes after generation `have`, or None when
        one named none or the log no longer reaches back to `have`."""
        snap = getattr(self.store, "changes_snapshot", None)
        log = snap() if snap else []
        # the log must reach back to `have` and forward to `gen` (a write bumps generation
        # just before it logs itself: not logged yet -> rebuild, never miss it)
        if not log or log[0][0] > have + 1 or not any(g == gen for g, _ in log):
            return None
        out: set[str] = set()
        for g, named in log:
            if g <= have or g > gen:
                continue
            if named is None:
                return None
            out |= named
        return out

    def _index(self, u: str, rec) -> None:
        for k, v in rec.items():
            self._tags.setdefault(k, set()).add(u)
            if isinstance(v, oh.Ref) and k != "id":
                t = ha.ref_to_uri(v.id)
                self._refs.setdefault((k, t), set()).add(u)
                self._referrers.setdefault(t, set()).add(u)
            elif isinstance(v, list) and k != "id":
                for t in _ref_uris(v):
                    self._referrers.setdefault(t, set()).add(u)
            elif type(v) is str:
                self._strs.setdefault((k, v), set()).add(u)

    def _unindex(self, u: str, rec) -> None:
        for k, v in rec.items():
            s = self._tags.get(k)
            if s is not None:
                s.discard(u)
            if isinstance(v, oh.Ref) and k != "id":
                t = ha.ref_to_uri(v.id)
                s = self._refs.get((k, t))
                if s is not None:
                    s.discard(u)
                s = self._referrers.get(t)
                if s is not None:
                    s.discard(u)
            elif isinstance(v, list) and k != "id":
                for t in _ref_uris(v):
                    s = self._referrers.get(t)
                    if s is not None:
                        s.discard(u)
            elif type(v) is str:
                s = self._strs.get((k, v))
                if s is not None:
                    s.discard(u)

    # ------------------------------------------------------------ reads
    def _acquire(self) -> None:
        t = time.perf_counter()
        self._lock.acquire()
        st = self.lock_stats
        st["waits"] += 1
        st["wait_s"] += time.perf_counter() - t
        t = time.perf_counter()
        try:
            self._fresh()
        except BaseException:
            self._lock.release()
            raise
        st["fresh_s"] += time.perf_counter() - t

    def get(self, uris: list[str]) -> dict[str, CachedRec]:
        self._acquire()
        try:
            recs = self._recs
        finally:
            self._lock.release()
        out = {u: recs[u] for u in uris if u in recs}
        if any(u.startswith("urn:point:calc") for u in out):  # served with their marks, decided now
            with self.pool.connection() as conn:
                out = ha.mark_outputs(conn, out)
        # a point's reporting status moves with the clock, not with writes: laid over the copy read, after the lock
        # (point_status reads the index itself), never cached
        return self.overlay.apply(out) if self.overlay is not None else out

    def nav(self, nav_uri: str | None) -> list[str]:
        """Haxall's nav tree from the records' own refs: the root is the sites
        (and any equip with no site), a site's children its equips (siteRef),
        an equip's its points (equipRef). Sorted URIs."""
        self._acquire()
        try:
            return self._nav(nav_uri, self._recs, self._tags)
        finally:
            self._lock.release()

    def _nav(self, nav_uri, recs, tags) -> list[str]:
        refs = self._refs
        equips, sites = tags.get("equip", set()), tags.get("site", set())
        if nav_uri is None:
            sited = set().union(*(refs.get(("siteRef", s), ()) for s in sites))
            return sorted(sites | (equips - sited))
        rec = recs.get(nav_uri)
        if rec is None:
            return []
        if "site" in rec:
            return sorted(refs.get(("siteRef", nav_uri), set()) & equips)
        if "equip" in rec:
            return sorted(refs.get(("equipRef", nav_uri), set()) & tags.get("point", set()))
        return []

    def match(self, node, scope=ha.EVERYTHING, live: bool = True) -> list[str] | None:
        """URIs (sorted) of the records the filter matches; None when the
        filter needs the SPARQL path. live=False judges curStatus/curErr as
        cached, never through the overlay: the overlay's own refresh reads the
        reporting rule's filter so, and must not call itself."""
        if scope is not ha.EVERYTHING and getattr(scope, "sparql", lambda v: None)("s"):
            return None
        if live and self.overlay is not None and _LIVE_STATUS.search(repr(node)):
            return self._match_live(node)
        self._acquire()  # held throughout: a dirty-point rebuild changes the tag sets in place
        t0 = time.perf_counter()
        try:
            key = (node, self._version)
            if key in self._matches:
                self._matches.move_to_end(key)
                return self._matches[key]
            recs, tags, order = self._recs, self._tags, self._order
            try:
                cands = self._candidates(node, tags)
                pred = self._compile(node, recs)
                if cands is None:
                    out = [u for u in order if pred(recs[u])]
                else:
                    out = sorted(u for u in cands if pred(recs[u]))
            except _Unsupported:
                return None
            self._matches[key] = out
            while len(self._matches) > 32:
                self._matches.popitem(last=False)
            return out
        finally:
            self.lock_stats["match_s"] += time.perf_counter() - t0
            self._lock.release()

    def _match_live(self, node) -> list[str] | None:
        """A filter on curStatus or curErr is judged on the records as read (point_status overlays them), not as
        cached, so `curStatus=="ok"` never matches a point that is not reporting. Not cached: it moves with the
        clock. The overlay reads the index itself, so it runs after the lock."""
        self._acquire()
        try:
            recs, order = self._recs, self._order
            try:  # every record: the tag index holds the cached status, which may not be the one read
                pred = self._compile(node, recs)
            except _Unsupported:
                return None
            pool = {u: recs[u] for u in order}
        finally:
            self._lock.release()
        live = self.overlay.apply(pool)
        return [u for u, r in live.items() if pred(r)]

    def _candidates(self, node, tags) -> set[str] | None:
        """A superset of the matches from the tag index (None: every record)."""
        if isinstance(node, hisquery.Has):
            return tags.get(node.name, set())
        if isinstance(node, hisquery.Cmp):
            if node.op == "==" and type(node.value) is str:
                return self._strs.get((node.name, node.value), set())
            if node.op == "==" and isinstance(node.value, hisquery.Ref):
                if node.name == "id":  # (C1) a record's own id isn't in the ref index: it is the record's key
                    u = ha.ref_to_uri(node.value.id)
                    return {u} if u in self._recs else set()
                return self._refs.get((node.name, node.value.id), set())
            return tags.get(node.name, set())
        if isinstance(node, hisquery.Path):
            if len(node.hops) == 1:  # exact: the records whose ref points at a record the leaf matches
                leaf = self._compile(node.leaf, self._recs)
                cands = self._candidates(node.leaf, tags)
                targets = (u for u in (self._order if cands is None else cands) if leaf(self._recs[u]))
                hop, refs = node.hops[0], self._refs
                return set().union(*(refs.get((hop, t), ()) for t in targets))
            return tags.get(node.hops[0], set())
        if isinstance(node, hisquery.And):
            a, b = self._candidates(node.left, tags), self._candidates(node.right, tags)
            if a is None:
                return b
            if b is None:
                return a
            return a & b if len(a) <= len(b) else b & a
        if isinstance(node, hisquery.Or):
            a, b = self._candidates(node.left, tags), self._candidates(node.right, tags)
            return None if a is None or b is None else a | b
        return None  # not: no superset from the index

    def _compile(self, node, recs):
        """The filter as a predicate on a record (Haystack semantics: a
        comparison on a missing tag is false; Numbers compare only with the
        same unit; `a->b` follows the Ref in `a`)."""
        if isinstance(node, hisquery.Has):
            name = node.name
            return lambda r: r.get(name) is not None
        if isinstance(node, hisquery.Cmp):
            name, op, want = node.name, node.op, node.value
            ha.check_comparison(op, want)  # (C2) one the engine can't evaluate is an error, not an empty answer
            if isinstance(want, hisquery.Num):
                _units_comparable(name, op, want, recs)
            if isinstance(want, hisquery.Ref):
                target = want.id

                def ref_cmp(r):
                    have = r.get(name)
                    if have is None:
                        return False
                    same = isinstance(have, oh.Ref) and ha.ref_to_uri(have.id) == target
                    return same if op == "==" else not same
                return ref_cmp
            return lambda r: ha._cmp_live(r.get(name), op, want)
        if isinstance(node, hisquery.Path):
            hops, leaf = node.hops, self._compile(node.leaf, recs)

            def path(r):
                for h in hops:
                    ref = r.get(h)
                    if not isinstance(ref, oh.Ref):
                        return False
                    r = recs.get(ha.ref_to_uri(ref.id))
                    if r is None:
                        return False
                return leaf(r)
            return path
        if isinstance(node, hisquery.Not):
            inner = self._compile(node.node, recs)
            return lambda r: not inner(r)
        if isinstance(node, hisquery.And):
            a, b = self._compile(node.left, recs), self._compile(node.right, recs)
            return lambda r: a(r) and b(r)
        if isinstance(node, hisquery.Or):
            a, b = self._compile(node.left, recs), self._compile(node.right, recs)
            return lambda r: a(r) or b(r)
        raise _Unsupported


def _units_comparable(name: str, op: str, want, recs) -> None:
    """QA regression 7: `area > 100` against areas in ft², or `area > 100kg`, answered nothing, silently.
    Numbers compare only in one unit (Haxall; units aren't converted), so when the tag holds numbers but
    none in the literal's unit, the answer would be empty for that reason alone: an error that says so."""
    unit = want.unit or None
    seen: dict = {}
    for r in recs.values():
        v = r.get(name)
        if isinstance(v, oh.Number):
            u = v.unit or None
            if u == unit:
                return
            seen[u] = seen.get(u, 0) + 1
    if not seen:
        return
    has = ", ".join(f"{u or 'no unit'} ({n})" for u, n in sorted(seen.items(), key=lambda x: -x[1]))
    u0 = next(iter(sorted(seen.items(), key=lambda x: -x[1])))[0]
    num = f"{want.val:g}"
    raise hisquery.HisQueryError(f"{name} holds numbers in {has}, none {'in ' + unit if unit else 'without a unit'}: "
                                 f"numbers compare only in the same unit (not converted); write {name} {op} {num}{u0 or ''}")

