"""Tagging changes as change sets: previewed, applied, undone, audited, exported and re-applied.

A change set is a list of operations, each plain JSON:

    {"op": "tags",  "id": uri, "set": {tag: value}, "remove": [tag]}     value: true (marker), a number,
                                                                          {"val", "unit"}, text, {"ref": uri}
    {"op": "equip", "id": uri, "dis": text, "site": uri, "tags": {...}}   a new equip on a site
    {"op": "move",  "id": point uri, "equip": equip uri}                 a point onto an equip (equipRef)
    {"op": "unassign", "id": point uri}                                   a point off its equip (no equipRef);
                                                                          one on a site only through its equip
                                                                          keeps it (its siteRef written)
    {"op": "site",  "id": equip uri, "site": site uri}                   an equip onto a site
    {"op": "drop",  "id": equip uri}                                      remove an equip with nothing on it
                                                                          (or whose points the set moves first)

Every id, equip, site and ref is checked as a SPARQL IRI (record_edit.is_iri) before anything is written or
queried, and every operation of a set is checked before the first is written.

`preview` says what each operation changes (before and after, in tags) and which installed rules and calcs
would see different records; nothing is written. `apply` writes them under the node's record lock
(edit.lock, which the record editor's routes take too), keeping the exact triples each operation added and
removed (only those its tags, links or record cover: _scope), so `undo` puts back exactly what was there,
typed values included; a failure part way puts back what was written. It logs every record's change in
record_edits with the change set's id, with the write. `undo` claims the change set first (one undo at a
time) and, under the same lock, refuses (Conflict, naming the later change) unless every triple the change
added is still there and every one it removed still gone; other writes to the same records (a calc linking
its output to an equip, a source's other tags) don't stop it and aren't touched.

Both then bring up to date only the calcs, KPIs and rules whose targets or inputs changed: their bindings
are compared before and after, a changed target's stored span is dropped so the calc engine
recomputes it (calc_engine.run_calc, the same machinery its tick uses), and a changed rule is judged again
(alarms.evaluate / apply). Nothing else is rerun.

A tags op removing `unit` says the point has no unit: besides the tag, it marks the point (ha.NO_UNIT, a
Baler triple, not a tag) so the unit its history rows carry isn't shown either: the record, the Haystack read
(curVal) and hisRead, and the tagging snapshot then read no unit. The unit it had is kept as
srcUnit (unless it has one). Setting `unit` again takes the mark away.

`export` writes a session (its applied change sets, in order) as a file; `reapply` takes one back, previewed
first: ids are kept, so a session exported from one copy of a site re-applies to another copy of it.
"""

from __future__ import annotations

import json
import re
import time
import uuid

from baler import haystack_api as ha
from baler import record_edit
from baler import sparql_terms as sq

SCHEMA = """CREATE TABLE IF NOT EXISTS tagging_changes (
    id TEXT PRIMARY KEY, ts REAL NOT NULL, who TEXT, title TEXT, session TEXT, ops TEXT NOT NULL,
    inverse TEXT NOT NULL, refreshed TEXT, undone_at REAL, undone_by TEXT, source TEXT)"""
OPS = ("tags", "equip", "move", "unassign", "site", "drop")
NEW_ID = re.compile(r"urn:equip:[A-Za-z0-9._:/~-]{1,200}")  # as tagwork._slug makes them
_HAS_PART = "https://brickschema.org/schema/Brick#hasPart"
_HAS_POINT = "https://brickschema.org/schema/Brick#hasPoint"
_IS_POINT_OF = "https://brickschema.org/schema/Brick#isPointOf"


class ChangeError(ValueError):
    pass


def ensure(app) -> None:
    with app.pool.connection() as conn:
        conn.execute(SCHEMA)
        if "source" not in {r[1] for r in conn.execute("PRAGMA table_info(tagging_changes)")}:
            conn.execute("ALTER TABLE tagging_changes ADD COLUMN source TEXT")  # where a change came from


# ------------------------------------------------------------------ reading what is there

def _term(b: dict) -> str:
    """A SPARQL JSON binding as the term it was, to write back exactly (lexical form, datatype, language)."""
    if b.get("type") == "uri":
        return sq.iri(b["value"])
    if b.get("type") == "literal":
        return sq.lit(b["value"], datatype=b.get("datatype"), lang=b.get("xml:lang"))
    raise ChangeError("a record holding a blank node can't be changed here (it couldn't be put back exactly)")


def _snap(app, uri: str) -> set[tuple[str, str, str]]:
    """Every triple with `uri` as subject or object, each term as SPARQL text: what undo puts back."""
    t = sq.iri(uri)
    out = {(t, _term(r["p"]), _term(r["o"])) for r in app.store.select(f"SELECT ?p ?o WHERE {{ {t} ?p ?o }}")}
    return out | {(_term(r["s"]), _term(r["p"]), t) for r in app.store.select(f"SELECT ?s ?p WHERE {{ ?s ?p {t} }}")}


def _scope(op: dict):
    """Which of a record's triples an operation may change: only these go in its step, so a write to the
    same record's other tags (ingest, a calc linking its output) is neither taken back nor compared."""
    from baler.store import HAYSTACK, HTZ, HUNIT

    uri, kind = sq.iri(op["id"]), op["op"]
    if kind in ("equip", "drop"):  # the whole record
        return lambda t: True
    if kind == "unassign":  # the links, and the siteRef it may keep
        site_ref = sq.iri(str(HAYSTACK.siteRef))
        return lambda t: (t[0] == uri and t[1] in (sq.iri(_IS_POINT_OF), site_ref)) or \
            (t[2] == uri and t[1] == sq.iri(_HAS_POINT))
    if kind == "move":
        return lambda t: (t[0] == uri and t[1] == sq.iri(_IS_POINT_OF)) or (t[2] == uri and t[1] == sq.iri(_HAS_POINT))
    if kind == "site":
        return lambda t: t[2] == uri and t[1] == sq.iri(_HAS_PART)
    tags = list(op.get("set") or {}) + list(op.get("remove") or [])
    preds = {sq.iri(str(ns[t])) for t in tags for ns in (HAYSTACK, HUNIT, HTZ)}
    if "unit" in tags:  # no unit: the mark, and the unit it had (_write_tags)
        preds |= {sq.iri(ha.NO_UNIT), sq.iri(str(HAYSTACK.srcUnit))}
    has_tag, names = sq.iri(str(HAYSTACK.hasTag)), {sq.lit(t) for t in tags}
    return lambda t: t[0] == uri and (t[1] in preds or (t[1] == has_tag and t[2] in names))


def _rec(app, uri: str) -> dict | None:
    import openhay as oh

    got = [r for r in app.backend.read_ids([oh.Ref(ha.uri_to_ref(uri))]) if r]
    return got[0] if got else None


def _plain(v):
    """A tag value for showing: the edit API's form where it has one, else Hayson."""
    import openhay as oh

    if v is oh.MARKER:
        return True
    if isinstance(v, oh.Number):
        return {"val": float(v.val), "unit": v.unit} if v.unit else float(v.val)
    if isinstance(v, oh.Ref):
        return {"ref": ha.ref_to_uri("@" + str(v.id))}
    if isinstance(v, (str, int, float)) and not isinstance(v, bool):
        return v
    return oh.to_hayson(v)


def _equip_of(app, point_uri: str) -> str | None:
    rows = app.store.select(f"SELECT ?e WHERE {{ {sq.iri(point_uri)} {sq.iri(_IS_POINT_OF)} ?e }} LIMIT 1")
    return rows[0]["e"]["value"] if rows else None


def _site_kept(app, point: str) -> str | None:
    """The site a point is on only through its equip (no siteRef of its own, no site holding it): taken off
    the equip, it keeps that site as its own siteRef. None when it has its own, or none at all."""
    from baler.store import HAYSTACK

    t = sq.iri(point)
    own = app.store.select(f"SELECT ?o WHERE {{ {{ {t} {sq.iri(str(HAYSTACK.siteRef))} ?o }} UNION "
                           f"{{ ?o {sq.iri(_HAS_PART)} {t} }} }} LIMIT 1")
    return None if own else _site_of(app, point)


def _site_of(app, uri: str) -> str | None:
    site = (_rec(app, uri) or {}).get("siteRef")
    return ha.ref_to_uri("@" + str(site.id)) if site is not None else None


def _markers(rec) -> set[str]:
    import openhay as oh

    return {k for k, v in (rec or {}).items() if v is oh.MARKER}


# ------------------------------------------------------------------ checking, against the set so far

class _Plan:
    """What the change set has done by the operation being checked: equips it made (and on which site),
    records it dropped, points it moved, equips it put on a site."""

    def __init__(self):
        self.made: dict[str, str | None] = {}
        self.gone: set[str] = set()
        self.equip: dict[str, str] = {}
        self.site: dict[str, str] = {}

    def exists(self, app, uri) -> bool:
        return uri not in self.gone and (uri in self.made or record_edit.exists(app.store, uri))

    def has(self, app, uri, marker: str) -> bool:
        if uri in self.gone:
            return False
        if uri in self.made:
            return marker == "equip"
        return marker in _markers(_rec(app, uri))

    def site_of_equip(self, app, eq) -> str | None:
        if eq in self.site:
            return self.site[eq]
        return self.made[eq] if eq in self.made else _site_of(app, eq)

    def site_of_point(self, app, pt) -> str | None:
        return self.site_of_equip(app, self.equip[pt]) if self.equip.get(pt) else _site_of(app, pt)

    def equip_of(self, app, pt) -> str | None:
        return self.equip[pt] or None if pt in self.equip else _equip_of(app, pt)


def _check_value(uri: str, tag: str, v) -> None:
    from rdflib import URIRef

    from baler.single import clinical

    bad = clinical.check_tag(tag, v)  # #408: the room a unit serves is one of the room types; "Clinical" is refused
    if bad:
        raise ChangeError(bad)

    if isinstance(v, dict) and "ref" in v:
        if set(v) != {"ref"} or (v["ref"] and not record_edit.is_iri(v["ref"])):
            raise ChangeError(f"{tag}: a ref is {{\"ref\": record id}}")
        return
    try:
        record_edit._value_triples(URIRef(uri), tag, v)
    except TypeError as exc:
        raise ChangeError(str(exc)) from exc


def _no_command(uri: str, tags, removes=()) -> None:
    """A change set never sets or changes a tag a command depends on (edit.command_affecting), nor takes a limit
    away (edit.command_removal_refused): that is the admin record editor's (write_guard holds the rule; this
    says so first, in the operation's own words)."""
    from baler.single import edit

    got, gone = edit.command_tags(tags), edit.command_removals(removes)
    if got:
        raise ChangeError(edit.command_refusal(", ".join(got), f"{uri}: "))
    if gone:
        raise ChangeError(edit.command_refusal(", ".join(gone), f"{uri}: ", removing=True))


def _command_triples(triples) -> list[str]:
    """The command-affecting tags (edit.command_affecting) among triples written as SPARQL text: a marker (hasTag "x") or a
    value tag (haystack:x, its unit, its time zone)."""
    from baler.single import edit
    from baler.store import HAYSTACK, HTZ, HUNIT

    has_tag, out = sq.iri(str(HAYSTACK.hasTag)), []
    for _s, p, o in triples:
        if p == has_tag:
            m = re.fullmatch(r'"((?:[^"\\]|\\.)*)"(?:\^\^.*|@.*)?', o)
            name = m.group(1) if m else o
        else:
            name = next((p[len(ns) + 1:-1] for ns in (str(HAYSTACK), str(HUNIT), str(HTZ))
                         if p.startswith("<" + ns) and p.endswith(">")), None)
        if name is not None and edit.command_affecting(name):
            out.append(name)
    return sorted(set(out))


def _check(app, op, plan: _Plan | None = None) -> None:
    """Refuse an operation that can't apply, in plain words (ChangeError), before anything is written.
    `plan`: what the operations before it in the same change set do; this one is added to it."""
    plan = plan if plan is not None else _Plan()
    if not isinstance(op, dict) or op.get("op") not in OPS:
        raise ChangeError(f"each operation is one of {', '.join(OPS)}")
    uri = op.get("id")
    if not isinstance(uri, str) or not uri.startswith("urn:") or not record_edit.is_iri(uri):
        raise ChangeError("each operation names a record id (urn:...)")
    kind = op["op"]
    if kind == "equip":
        site = op.get("site")
        if not NEW_ID.fullmatch(uri):  # a new id is plain (QA4: #, ', %3E, look-alikes and 20,000 characters were taken)
            raise ChangeError("a new equip's id is urn:equip: then up to 200 letters, digits and . _ - : / ~")
        if record_edit.exists(app.store, uri) or uri in plan.made:
            raise ChangeError(f"{uri} exists already")
        if site is not None and (not record_edit.is_iri(site) or not plan.has(app, site, "site")):
            raise ChangeError(f"no site {site}")
        if not isinstance(op.get("dis"), str) or not op["dis"].strip():
            raise ChangeError("a new equip needs a name (dis)")
        tags = op.get("tags") or {}
        if not isinstance(tags, dict):
            raise ChangeError("tags is {tag: value}")
        _no_command(uri, tags)
        for t, v in tags.items():
            record_edit._check_tag(t)
            if t == "dis" or (isinstance(v, dict) and "ref" in v):
                raise ChangeError(f"{t}: set it with a tags operation after the equip is made")
            _check_value(uri, t, v)
        plan.made[uri] = site
        return
    if not plan.exists(app, uri):
        raise ChangeError(f"no record {uri}")
    if kind == "tags":
        sets, removes = op.get("set") or {}, op.get("remove") or []
        if not isinstance(sets, dict) or not isinstance(removes, list):
            raise ChangeError("set is {tag: value}, remove is [tag]")
        if not sets and not removes:
            raise ChangeError(f"{uri}: nothing to set or remove")
        for t in list(sets) + removes:
            record_edit._check_tag(t)
        if set(sets) & set(removes):
            raise ChangeError(f"both set and removed: {', '.join(sorted(set(sets) & set(removes)))}")
        _no_command(uri, sets, removes)  # taking a marker or a route away is allowed (the point can do less)
        for t, v in sets.items():
            _check_value(uri, t, v)
    elif kind == "move":
        eq = op.get("equip")
        if not plan.has(app, uri, "point"):
            raise ChangeError(f"{uri} isn't a point: only points move onto an equip")
        if not record_edit.is_iri(eq) or not plan.has(app, eq, "equip"):
            raise ChangeError(f"no equip {eq}")
        here, there = plan.site_of_point(app, uri), plan.site_of_equip(app, eq)
        if here and here != there:
            raise ChangeError(f"{eq} is on {there or 'no site'}, the point on {here}: a point moves within its site")
        plan.equip[uri] = eq
    elif kind == "unassign":
        if not plan.has(app, uri, "point"):
            raise ChangeError(f"{uri} isn't a point: only a point is taken off its equip")
        if not plan.equip_of(app, uri):
            raise ChangeError(f"{uri} is on no equip")
        plan.equip[uri] = ""
    elif kind == "site":
        st = op.get("site")
        if not plan.has(app, uri, "equip"):
            raise ChangeError(f"{uri} isn't an equip: only an equip is put on a site")
        if not record_edit.is_iri(st) or not plan.has(app, st, "site"):
            raise ChangeError(f"no site {st}")
        plan.site[uri] = st
    elif kind == "drop":
        if plan.has(app, uri, "site") or not plan.has(app, uri, "equip"):
            raise ChangeError(f"{uri} isn't an equip: only an equip is dropped here (sites and points through "
                              "the record editor)")
        from baler.single import edit

        under = set() if uri in plan.made else set(edit.children(app, uri))
        under = {c for c in under if c not in plan.gone and c not in plan.site and plan.equip.get(c, uri) == uri}
        under |= {p for p, e in plan.equip.items() if e == uri and p not in plan.gone}
        if under:
            raise ChangeError(f"{uri} still has {len(under)} records on it (e.g. {min(under)}): move or drop "
                              "them first in the same change set")
        plan.gone.add(uri)


# ------------------------------------------------------------------ writing

def _write(app, delete, insert) -> None:
    """Triples out and in (terms as SPARQL text, from _snap or _triple), in one update."""
    parts = []
    if delete:
        parts.append("DELETE DATA { " + sq.data(delete) + " }")
    if insert:
        parts.append("INSERT DATA { " + sq.data(insert) + " }")
    if parts:
        app.store.update(" ;\n".join(parts))


def _triple(s: str, p: str, o: str) -> tuple[str, str, str]:
    return sq.iri(s), sq.iri(p), sq.iri(o)


_XSD_BOOL = "http://www.w3.org/2001/XMLSchema#boolean"


def _no_unit_src(app, uri: str, sets: dict) -> str | None:
    """The unit a point reads with now (its tag, else its history's), to keep as srcUnit when its unit is
    removed; None if it has a srcUnit already (or no unit)."""
    rec = _rec(app, uri) or {}
    if "srcUnit" in rec or "srcUnit" in sets or not rec.get("unit"):
        return None
    return str(rec["unit"])


def _write_tags(app, uri: str, sets: dict, removes: list) -> None:
    import openhay as oh
    from rdflib import URIRef

    from baler import ingest

    refs = {k: v for k, v in sets.items() if isinstance(v, dict) and "ref" in v}
    plain = {k: v for k, v in sets.items() if k not in refs}
    if "unit" in removes or "unit" in sets:
        app.store.update(f"DELETE WHERE {{ {sq.iri(uri)} {sq.iri(ha.NO_UNIT)} ?o }}")
    if "unit" in removes:  # no unit, its history's neither; the one it had kept as srcUnit
        was = _no_unit_src(app, uri, sets)
        if was:
            plain = {**plain, "srcUnit": was}
        _write(app, [], [(sq.iri(uri), sq.iri(ha.NO_UNIT), sq.lit("true", datatype=_XSD_BOOL))])
    body = {}
    if plain:
        body["set"] = plain
    if removes or refs:
        body["remove"] = list(removes) + [k for k in refs if k not in removes]
    if body:
        record_edit.apply_edit(app.store, uri, body)
    for k, v in refs.items():
        if v["ref"]:
            app.store.add_many([(URIRef(uri), p, o) for p, o in
                                ingest._tag_triples(k, oh.Ref(record_edit.iri(v["ref"])))])  # the literal holds the URI


def _scopes_with(app, uri: str) -> dict:
    """The dashboards whose scope names `uri`: {dashboard id: [sites|equips, the entry as written]}."""
    out = {}
    with app.pool.connection() as conn:
        for did, scope in conn.execute("SELECT id, scope FROM dashboards").fetchall():
            sc = json.loads(scope or "{}")
            for k in ("sites", "equips"):
                for x in sc.get(k) or []:
                    if ha.ref_to_uri(str(x)) == uri:
                        out[did] = [k, x]
    return out


def _rescope(app, scopes: dict) -> None:
    """Put a dropped equip back in the dashboard scopes it was taken out of (those still there)."""
    with app.pool.connection() as conn, conn.transaction():
        for did, (k, x) in scopes.items():
            row = conn.execute("SELECT scope FROM dashboards WHERE id = ?", (did,)).fetchone()
            if row is None:
                continue
            sc = json.loads(row[0] or "{}")
            if x not in (sc.get(k) or []):
                sc[k] = [*(sc.get(k) or []), x]
                conn.execute("UPDATE dashboards SET scope = ? WHERE id = ?", (json.dumps(sc), did))


def _apply_one(app, op: dict) -> dict:
    """Write one (checked) operation. Returns what undo needs beyond the record's triples."""
    uri = op["id"]
    if op["op"] == "equip":
        record_edit.create_record(app.store, "equip", uri, {"dis": op["dis"], "tags": op.get("tags") or {}},
                                  op.get("site"))
        return {"made": True}
    elif op["op"] == "tags":
        _write_tags(app, uri, op.get("set") or {}, op.get("remove") or [])
    elif op["op"] in ("move", "unassign"):
        keep = _site_kept(app, uri) if op["op"] == "unassign" else None
        rows = app.store.select(f"SELECT ?e WHERE {{ {{ {sq.iri(uri)} {sq.iri(_IS_POINT_OF)} ?e }} UNION "
                                f"{{ ?e {sq.iri(_HAS_POINT)} {sq.iri(uri)} }} }}")
        old = {r["e"]["value"] for r in rows}
        _write(app, [t for e in old for t in (_triple(uri, _IS_POINT_OF, e), _triple(e, _HAS_POINT, uri))],
               [_triple(uri, _IS_POINT_OF, op["equip"]), _triple(op["equip"], _HAS_POINT, uri)] if op["op"] == "move" else [])
        if keep:
            import openhay as oh
            from rdflib import URIRef

            from baler import ingest

            app.store.add_many([(URIRef(uri), p, o) for p, o in ingest._tag_triples("siteRef", oh.Ref(record_edit.iri(keep)))])
    elif op["op"] == "site":  # an equip onto a site (the site hasPart it: siteRef)
        old = _site_of(app, uri)
        _write(app, [_triple(old, _HAS_PART, uri)] if old else [], [_triple(op["site"], _HAS_PART, uri)])
    elif op["op"] == "drop":  # the record editor's delete: the graph, then what names it outside the graph
        from baler.single import edit

        scopes = _scopes_with(app, uri)
        record_edit.delete_record(app.store, uri)
        edit.forget(app, [uri])
        return {"scopes_removed": scopes} if scopes else {}
    return {}


def _revert(app, step: dict) -> dict:
    """Undo one step: its triples back as they were, dashboard scopes too. Returns the step's own extras."""
    _write(app, step["added"], step["removed"])
    if step.get("scopes_removed"):
        _rescope(app, step["scopes_removed"])
        return {"scopes_added": step["scopes_removed"]}
    if step.get("scopes_added"):
        from baler.single import edit

        edit.forget(app, [step["id"]])
        return {"scopes_removed": step["scopes_added"]}
    return {}


def _revert_all(app, steps: list[dict]) -> None:
    for step in reversed(steps):
        _revert(app, step)


def _run_ops(app, ops: list[dict]) -> list[dict]:
    """Write checked operations in order; each step keeps the triples its operation added and removed
    (within its _scope). On any failure what was written so far is put back and the error raised again."""
    steps: list[dict] = []
    try:
        for op in ops:
            keep = _scope(op)
            whole = _snap(app, op["id"])
            before = {t for t in whole if keep(t)}
            step: dict = {"id": op["id"]}
            try:
                step.update(_apply_one(app, op))
            finally:
                now = _snap(app, op["id"])
                after = {t for t in now if keep(t)}
                step["added"], step["removed"] = sorted(after - before), sorted(before - after)
                steps.append(step)
            # whatever the operation (_check refuses them by name first): no change set leaves a record with a
            # command-affecting tag it didn't have, in or out of the operation's scope (edit.command_affecting)
            gained = _command_triples(now - whole)
            if gained:
                from baler.single import edit

                # outside its scope the step doesn't hold them, so take them out here: those alone, not whatever
                # else landed on the record meanwhile (a device's own message doesn't take edit.lock)
                extra = sorted(t for t in now - whole - after if _command_triples([t]))
                if extra:
                    _write(app, extra, [])
                raise ChangeError(edit.command_refusal(", ".join(gained), f"{op['id']}: "))
    except BaseException:
        _revert_all(app, steps)
        raise
    return steps


def _run_undo(app, old: list[dict]) -> list[dict]:
    """A change set's steps taken back, last first; returns the undo's own steps (each the reverse)."""
    steps: list[dict] = []
    try:
        for s in reversed(old):
            extra = _revert(app, s)
            steps.append({"id": s["id"], "added": s["removed"], "removed": s["added"], **extra})
    except BaseException:
        _revert_all(app, steps)
        raise
    return steps


def _commit(app, write, logged: list[tuple[str, dict]], who, title, session, ops, recompute: bool,
            source: dict | None = None) -> dict:
    """Under the record lock: write (`write()` returns the steps), then log it (record_edits, one per
    record, and the change set with its steps) in one transaction; a failure before the log is in puts
    the graph back. Then, unlocked, refresh: a failure there is a warning, the change stands."""
    from baler.single import edit

    cid = uuid.uuid4().hex[:12]
    # read before the lock (every calc's bind, every rule's filter): it only tells refresh what to rerun, and
    # a write landing between it and the lock just makes refresh rerun a little more
    before = _bindings(app) if recompute else None
    with edit.lock(app):
        try:
            steps = write()
        except SyntaxError as exc:  # the store couldn't parse a value written (already put back)
            raise ChangeError(f"the graph store refused a value: {exc}") from exc
        now = time.time()
        try:
            with app.pool.connection() as conn, conn.transaction():
                for uri, op in logged:
                    conn.execute("INSERT INTO record_edits (ts, entity_uri, action, user_sub, detail) "
                                 "VALUES (?, ?, ?, ?, ?)", (now, uri, "tagging", None, json.dumps(
                                     {"change": cid, "title": title, "op": op, "by": who,
                                      **({"source": source} if source else {})}, default=str)))
                conn.execute("INSERT INTO tagging_changes (id, ts, who, title, session, ops, inverse, source) "
                             "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                             (cid, now, who, title, session, json.dumps(ops), json.dumps({"steps": steps}),
                              json.dumps(source) if source else None))
        except BaseException:
            _revert_all(app, steps)
            raise
    out = {"id": cid, "applied": len(ops)}
    if not recompute:
        refreshed = {"skipped": True}
    else:
        try:
            refreshed = refresh(app, before)
        except Exception as exc:  # noqa: BLE001 - written and logged: the calcs catch up on their tick
            refreshed = {"error": f"{type(exc).__name__}: {exc}"}
            out["warning"] = f"the change is applied, but refreshing the calcs and rules it reached failed: {exc}"
    # a calc the refresh bound to a record this change made: its output is the change's too (undo drops it)
    outputs = _outputs_on(app, [s["id"] for s in steps if s.get("made")],
                          {c["id"] for c in refreshed.get("calcs") or [] if isinstance(c, dict)})
    with app.pool.connection() as conn:
        conn.execute("UPDATE tagging_changes SET refreshed = ?, inverse = ? WHERE id = ?",
                     (json.dumps(refreshed, default=str), json.dumps({"steps": steps, "outputs": outputs}), cid))
    return {**out, "refreshed": refreshed}


def _calc_of(uri: str) -> int | None:
    m = re.match(r"^<?urn:point:calc/(\d+)/", uri)
    return int(m.group(1)) if m else None


def _outputs_on(app, records: list[str], calc_ids: set) -> list[dict]:
    """The calc outputs linked to `records` by the calcs in `calc_ids`: [{calc, target, point}]."""
    from baler.single import calcs

    out = []
    for rec in records:
        for r in app.store.select(f"SELECT ?p WHERE {{ ?p {sq.iri(_IS_POINT_OF)} {sq.iri(rec)} }}"):
            n = _calc_of(r["p"]["value"])
            if n in calc_ids and r["p"]["value"] == calcs.output_of(app, n, rec):
                out.append({"calc": n, "target": rec, "point": r["p"]["value"]})
    return out


# ------------------------------------------------------------------ what a change touches downstream

def _bindings(app) -> dict:
    """Every enabled calc's bound targets and inputs, and every enabled rule's matching points (the ones not
    run as calcs): the signature compared before and after a change."""
    from baler.single import alarms, calcs

    out = {"calcs": {}, "rules": {}}
    with app.pool.connection() as conn:
        defs = calcs._all(conn)
        enabled = {r[0] for r in conn.execute("SELECT id FROM calcs WHERE enabled = 1")}
    for cid, d in defs.items():
        if cid not in enabled:
            continue
        try:
            b = calcs.bind(app, d, cid)
        except Exception as exc:  # noqa: BLE001 - a calc that can't bind now is noted, not fatal
            out["calcs"][cid] = {"error": str(exc)}
            continue
        out["calcs"][cid] = {r["target"]: sorted(calcs.points_of(r)) if not r["problems"] else ["?"] + r["problems"]
                             for r in b["bound"]}
    for r in alarms.rules(app, enabled_only=True):
        if r.get("calc_id"):
            continue
        try:
            out["rules"][r["id"]] = sorted(str(x["id"].id) for x in app.backend.read_filter(r["filter"], None))
        except Exception as exc:  # noqa: BLE001
            out["rules"][r["id"]] = ["?", str(exc)]
    return out


def refresh(app, before: dict, after: dict | None = None) -> dict:
    """Bring up to date only what the change reached: calcs whose targets or inputs differ (the changed
    targets' spans dropped, so they are computed again), and rules whose matching points differ. Runs as the
    engine (script.as_engine), on whoever's request: it is the engine's work, of admin-saved code, done early;
    the requester only changed tags."""
    from baler.single import script

    with script.as_engine():
        return _refresh(app, before, after)


def _refresh(app, before: dict, after: dict | None = None) -> dict:
    from baler.single import alarms, calc_engine, calcs

    after = after if after is not None else _bindings(app)
    done = {"calcs": [], "rules": [], "unchanged_calcs": 0, "unchanged_rules": 0}
    with app.pool.connection() as conn:
        defs = calcs._all(conn)
    for cid, now in after["calcs"].items():
        was = before["calcs"].get(cid, {})
        if was == now:
            done["unchanged_calcs"] += 1
            continue
        changed = sorted(t for t in set(was) | set(now) if was.get(t) != now.get(t))
        with app.pool.connection() as conn:
            for t in changed:
                conn.execute("DELETE FROM calc_spans WHERE calc_id = ? AND target = ?", (cid, t))
        try:
            r = calc_engine.run_calc(app, cid, defs[cid])
            done["calcs"].append({"id": cid, "targets": changed, "rows": r.get("rows"), "errors": r.get("errors")})
        except Exception as exc:  # noqa: BLE001 - its own health records it on the next tick too
            done["calcs"].append({"id": cid, "targets": changed, "error": str(exc)})
    rules = {r["id"]: r for r in alarms.rules(app, enabled_only=True)}
    for rid, now in after["rules"].items():
        if before["rules"].get(rid) == now:
            done["unchanged_rules"] += 1
            continue
        res = alarms.evaluate(app, rules[rid])
        done["rules"].append({"id": rid, "name": rules[rid]["name"],
                              **(alarms.apply(app, rules[rid], res["matches"], judged=res) if res.get("ok")
                                 else {"error": res.get("error")})})
    return done


# ------------------------------------------------------------------ preview, apply, undo

def preview(app, ops: list[dict]) -> dict:
    """What each operation would change, nothing written: [{op, id, dis, before, after}] and the pack rules
    each touched point would newly match or stop matching (by its markers)."""
    from baler.single import rule_packs, tagbase

    out, errors, plan = [], [], _Plan()
    pack_rules = [(r["key"], r["name"], r["filter"]) for p in rule_packs.PACKS for r in p["rules"]]
    for i, op in enumerate(ops):
        try:
            _check(app, op, plan)
        except ValueError as exc:
            errors.append({"index": i, "error": str(exc)})
            continue
        rec = _rec(app, op["id"])
        r = rec or {}
        row = {"index": i, "op": op["op"], "id": op["id"], "dis": str(r.get("dis") or r.get("navName") or op.get("dis") or "")}
        if op["op"] == "tags":
            before = {k: _plain(rec.get(k)) for k in list(op.get("set") or {}) + list(op.get("remove") or [])
                      if rec and k in rec}
            row["before"], row["after"] = before, {k: v for k, v in (op.get("set") or {}).items()}
            if "unit" in (op.get("remove") or []) and rec:
                was = _no_unit_src(app, op["id"], op.get("set") or {})
                if was:
                    row["after"]["srcUnit"] = was
            row["removed"] = [t for t in op.get("remove") or [] if rec and t in rec]
            m0 = _markers(rec)
            m1 = (m0 - set(op.get("remove") or [])) | {k for k, v in (op.get("set") or {}).items() if v is True}
            row["rules_gained"] = [n for k, n, f in pack_rules if tagbase.matches(m1, f) and not tagbase.matches(m0, f)]
            row["rules_lost"] = [n for k, n, f in pack_rules if tagbase.matches(m0, f) and not tagbase.matches(m1, f)]
        elif op["op"] == "move":
            row["before"] = {"equip": _equip_of(app, op["id"])}
            row["after"] = {"equip": op.get("equip")}
        elif op["op"] == "unassign":
            row["before"], row["after"] = {"equip": _equip_of(app, op["id"])}, {"equip": None}
            kept = _site_kept(app, op["id"])
            if kept:
                row["after"]["siteRef"] = {"ref": kept}
        elif op["op"] == "site":
            row["before"] = {"site": _site_of(app, op["id"])}
            row["after"] = {"site": op.get("site")}
        elif op["op"] == "equip":
            row["after"] = {"dis": op["dis"], "site": op.get("site"), "tags": op.get("tags") or {}}
        out.append(row)
    return {"changes": out, "errors": errors, "count": len(out)}


def apply(app, ops: list[dict], who: str | None, title: str = "", session: str | None = None,
          recompute: bool = True, source: dict | None = None) -> dict:
    """Write a change set: every operation checked first (ChangeError, nothing written), then written in
    order, each record's triples kept before and after so undo puts back exactly what was there; a failure
    part way puts back what was written. Logged with the write; then the calcs and rules it reached are
    refreshed."""
    ensure(app)
    if not isinstance(ops, list) or not ops:
        raise ChangeError("send ops (a list of change operations)")
    if session is not None and not isinstance(session, str):
        raise ChangeError("session is a name (text)")

    def write():  # checked and written under the record lock, with no other record write in between
        plan = _Plan()
        for op in ops:
            _check(app, op, plan)
        return _run_ops(app, ops)
    return _commit(app, write, [(op["id"], op) for op in ops], who, str(title or ""), session, ops, recompute, source)


class Conflict(ChangeError):
    """Undo refused: already undone, or the records have changed since (409)."""


def _changed_since(app, uri: str, cid: str, ts: float) -> str:
    from datetime import datetime, timezone

    with app.pool.connection() as conn:
        rows = conn.execute("SELECT ts, action, detail FROM record_edits WHERE entity_uri = ? AND ts >= ? "
                            "ORDER BY ts DESC, id DESC", (uri, ts)).fetchall()
    for at, action, detail in rows:
        d = json.loads(detail or "{}")
        if action == "tagging" and d.get("change") == cid:
            continue
        when = datetime.fromtimestamp(at, timezone.utc).isoformat(timespec="seconds")
        if action == "tagging":
            return (f"{uri} was changed since, at {when} by change set {d.get('change')} "
                    f"({d.get('title') or 'untitled'}): undo that first; nothing was undone")
        return f"{uri} was changed since, at {when} by a record edit ({action}, {d.get('by')}); nothing was undone"
    return f"{uri} has changed since this change set (not by a logged edit); nothing was undone"


def _named_by(app, uri: str) -> set[tuple[str, str, str]]:
    """Triples holding a Ref to `uri` (by its URI or its Haystack ref id)."""
    from rdflib import Literal

    from baler.store import HAYSTACK

    lits = sq.terms(Literal(x, datatype=HAYSTACK.Ref) for x in sorted({uri, ha.uri_to_ref(uri)}))
    rows = app.store.select(f"SELECT ?s ?p ?o WHERE {{ VALUES ?o {{ {lits} }} ?s ?p ?o }}")
    return {(_term(r["s"]), _term(r["p"]), _term(r["o"])) for r in rows}


def _check_undo(app, cid: str, ts: float, steps: list[dict], outputs: list[dict] = ()) -> None:
    """Conflict unless every triple the change set added is still there and every one it removed still
    gone (only those: the rest of each record is free to change), and no record outside it holds a Ref to
    an equip it made."""
    want: dict[tuple, tuple[bool, str]] = {}
    for s in steps:
        for t in s["added"]:
            want[tuple(t)] = (True, s["id"])
        for t in s["removed"]:
            want[tuple(t)] = (False, s["id"])
    snaps: dict[str, set] = {}
    for t, (present, rid) in want.items():
        if rid not in snaps:
            snaps[rid] = _snap(app, rid)
        if (t in snaps[rid]) != present:
            raise Conflict(_changed_since(app, rid, cid, ts))
    ours = {t for t, (present, _r) in want.items() if present}
    for s in steps:
        if s.get("made"):  # a record it made goes whole: nothing may have been added on it or naming it since
            own_outputs = {sq.iri(o["point"]) for o in outputs if o["target"] == s["id"]}
            extra = sorted(t for t in (snaps.get(s["id"]) or _snap(app, s["id"]))
                           if t not in ours and t[0] not in own_outputs and t[2] not in own_outputs)
            later = sorted({n for t in extra for n in (_calc_of(t[0]), _calc_of(t[2])) if n is not None})
            if later:
                from baler.single import calcs

                names = ", ".join(f"calc {n} ({(calcs.get(app, n) or {}).get('name') or 'deleted'})" for n in later)
                raise Conflict(f"{s['id']} was made by this change and {names} targets it since: change the calc's "
                               "targets so it no longer matches, then undo; nothing was undone")
            if extra:
                names = ", ".join(" ".join(x.strip("<>").rsplit("#", 1)[-1] for x in t) for t in extra[:5])
                raise Conflict(f"{s['id']} was made by this change and has {len(extra)} link(s) or tag(s) added "
                               f"since ({names}); move or remove those first; nothing was undone")
            held = sorted(t for t in _named_by(app, s["id"]) if t not in ours)
            if held:
                names = ", ".join(f"{t[0].strip('<>')} ({t[1].rsplit('#', 1)[-1].rstrip('>')})" for t in held[:5])
                raise Conflict(f"{s['id']} is named by {len(held)} Ref tag(s) made since: {names}; remove those "
                               "first; nothing was undone")


def undo(app, cid: str, who: str | None, may_delete: bool = True) -> dict:
    """Put back exactly what change set `cid` replaced, if what it wrote is still as it left it (else
    Conflict, naming the later change); logged, refreshed. Undoing a change set that made an equip deletes
    it: refused (PermissionError) unless `may_delete` (an admin, as DELETE /records). Claimed first, so two undos can't both run, and
    checked and reverted under the record lock, so no edit lands in between."""
    ensure(app)
    with app.pool.connection() as conn:
        row = conn.execute("SELECT inverse, undone_at, title, ts FROM tagging_changes WHERE id = ?",
                           (cid,)).fetchone()
    if row is None:
        raise LookupError("no such change")
    inv = json.loads(row[0])
    if str(row[2] or "").startswith("undo of "):
        raise Conflict("an undo isn't undone: apply the change again")
    if not isinstance(inv, dict) or not all(isinstance(t, list) for s in inv.get("steps", [])
                                            for t in s["added"] + s["removed"]):
        raise Conflict("this change was recorded before undo kept each record's triples: it can't be undone exactly")
    back = sorted({(st["id"], m) for st in inv.get("steps", []) for m in _command_triples(map(tuple, st["removed"]))})
    if back:  # it took a command marker or route away: putting one back is the admin record editor's, as setting it is
        from baler.single import edit

        raise ChangeError(f"this change took {', '.join(dict.fromkeys(m for _u, m in back))} off {back[0][0]}"
                          f"{f' and {len(back) - 1} more' if len(back) > 1 else ''}: putting it back would change what "
                          f"a command depends on, and {edit.COMMAND_REFUSAL}; nothing was undone")
    if not may_delete and any(s.get("made") for s in inv.get("steps", [])):
        raise PermissionError("removing equipment is for an admin: ask one to undo this (undoing it deletes "
                              "the equip this change made; nothing was undone)")
    with app.pool.connection() as conn:
        claimed = conn.execute("UPDATE tagging_changes SET undone_at = ?, undone_by = ? WHERE id = ? AND "
                               "undone_at IS NULL", (time.time(), who, cid)).rowcount
    if claimed != 1:
        raise Conflict("already undone")
    steps = [{**s, "added": [tuple(t) for t in s["added"]], "removed": [tuple(t) for t in s["removed"]]}
             for s in inv["steps"]]

    outputs = inv.get("outputs") or []

    def write():  # checked and reverted under the record lock (_commit's)
        from baler.single import calc_engine

        _check_undo(app, cid, row[3], steps, outputs)
        for o in outputs:  # the outputs its own refresh made on records it made: the calc loses that target
            calc_engine.drop_output(app, o["calc"], o["target"])
        return _run_undo(app, steps)
    try:
        res = _commit(app, write, [(u, {"op": "undo", "change": cid}) for u in dict.fromkeys(s["id"] for s in steps)],
                      who, f"undo of {cid}", None, [{"op": "undo", "change": cid}], True)
    except BaseException:
        with app.pool.connection() as conn:
            conn.execute("UPDATE tagging_changes SET undone_at = NULL, undone_by = NULL WHERE id = ?", (cid,))
        raise
    return {"undone": cid, "by": res["id"], "refreshed": res["refreshed"],
            **({"warning": res["warning"]} if res.get("warning") else {})}


def _sites_of(app, sets: dict[str, list]) -> dict[str, list[str]]:
    """{change id: the names of the sites its operations are on}, as the model has the records now; an undo's are
    those of the change it undid."""
    from baler.single import tagbase

    if not sets:
        return {}
    snap = tagbase.snapshot(app, None, with_stats=False)
    name = {s["uri"]: s["dis"] for s in snap["sites"].values()}
    where = {r["uri"]: snap["sites"][r["site"]]["dis"] if r["site"] in snap["sites"] else r.get("src_site")
             for r in [*snap["equips"].values(), *snap["points"].values()]}
    undone = [o["change"] for ops in sets.values() for o in ops if o.get("op") == "undo" and o["change"] not in sets]
    with app.pool.connection() as conn:
        for cid in undone:
            row = conn.execute("SELECT ops FROM tagging_changes WHERE id = ?", (cid,)).fetchone()
            sets = {**sets, cid: json.loads(row[0]) if row else []}

    def on(ops):
        return {name.get(o.get("site")) or where.get(o.get("id")) or where.get(o.get("equip")) for o in ops}
    return {cid: sorted(on([x for o in ops for x in (sets[o["change"]] if o.get("op") == "undo" else [o])]) - {None, ""})
            for cid, ops in sets.items()}


def history(app, limit: int = 100) -> list[dict]:
    ensure(app)
    with app.pool.connection() as conn:
        rows = conn.execute("SELECT id, ts, who, title, session, ops, undone_at, undone_by, refreshed, source FROM "
                            "tagging_changes ORDER BY ts DESC LIMIT ?", (limit,)).fetchall()
    sites = _sites_of(app, {r[0]: json.loads(r[5]) for r in rows})
    return [{"id": i, "ts": ts, "who": who, "title": t, "session": s, "count": len(json.loads(ops)),
             "undone_at": u, "undone_by": ub, "refreshed": json.loads(rf or "{}"), "sites": sites[i],
             "source": json.loads(src) if src else None}
            for i, ts, who, t, s, ops, u, ub, rf, src in rows]


def export(app, session: str | None = None) -> dict:
    """A session (or everything) as a file: the change sets still in force, oldest first."""
    ensure(app)
    with app.pool.connection() as conn:
        q = "SELECT id, ts, who, title, ops FROM tagging_changes WHERE undone_at IS NULL AND title NOT LIKE 'undo%'"
        args: tuple = ()
        if session:
            q += " AND session = ?"
            args = (session,)
        rows = conn.execute(q + " ORDER BY ts", args).fetchall()
    return {"format": "baler-tagging-session", "version": 1, "exported": time.time(), "session": session,
            "changes": [{"id": i, "ts": ts, "who": w, "title": t, "ops": json.loads(o)} for i, ts, w, t, o in rows]}


def reapply(app, doc: dict, who: str | None, dry_run: bool = True) -> dict:
    """A session file back in: its operations previewed (dry_run) or applied as one change set each. Ops
    that are already true (a new equip that exists, a point already on its equip) are skipped and counted."""
    if not isinstance(doc, dict) or doc.get("format") != "baler-tagging-session":
        raise ChangeError("not a tagging session file")
    if not isinstance(doc.get("changes") or [], list):
        raise ChangeError("changes is a list of change sets")
    sets = []
    for ch in doc.get("changes") or []:
        if not isinstance(ch, dict) or not isinstance(ch.get("ops") or [], list):
            raise ChangeError("each change set is {title, ops: [operation]}")
        ops, skipped = [], 0
        for op in ch.get("ops") or []:
            if not isinstance(op, dict) or not record_edit.is_iri(op.get("id")):
                raise ChangeError("each operation is {op, id: record id, ...}")
            if op.get("op") == "equip" and record_edit.exists(app.store, op["id"]):
                skipped += 1
                continue
            if op.get("op") == "move" and record_edit.is_iri(op.get("equip")) and \
                    _equip_of(app, op["id"]) == op["equip"]:
                skipped += 1
                continue
            if op.get("op") == "unassign" and _equip_of(app, op["id"]) is None:
                skipped += 1
                continue
            ops.append(op)
        sets.append((ch, ops, skipped))
    if dry_run:
        return {"dry_run": True, "changes": [{"title": ch.get("title"), "skipped": skipped, **preview(app, ops)}
                                             for ch, ops, skipped in sets]}
    plan = _Plan()  # every set checked, in order, before the first is applied
    for i, (ch, ops, _skipped) in enumerate(sets, 1):
        for op in ops:
            try:
                _check(app, op, plan)
            except ValueError as exc:
                raise ChangeError(f"change set {i} ({ch.get('title') or ch.get('id')}): {exc}; nothing was "
                                  "applied") from exc
    out = []
    for i, (ch, ops, skipped) in enumerate(sets, 1):
        if not ops:
            continue
        try:
            res = apply(app, ops, who, title=f"re-applied: {ch.get('title') or ch.get('id')}")
        except Exception as exc:
            done = ", ".join(o["id"] for o in out) or "none"
            raise ChangeError(f"change set {i} failed: {exc}. The sets before it were applied (change sets: "
                              f"{done}); undo them to go back") from exc
        out.append({"title": ch.get("title"), "skipped": skipped, **res})
    return {"dry_run": False, "changes": out}
