"""The one place every record write passes on its way to the graph: LocalStore.update (add_many, add_entity,
add_relationship and remove_relationship are all made of it), and the two rules it holds there for whoever is
writing.

Who is writing is a context (CTX), never guessed:
  - a request (the HTTP dispatcher opens one; `require` names its caller), or code a caller runs (a script's data
    calls, a job's script: `caller`);
  - a named machine path (MACHINES: a Haystack source, a field connector, a device's own reports, the engine,
    the install's own start-up), entered with `machine` or `machine_target` where that code starts;
  - nothing: refused. A graph write by no caller and no named machine path is a bug.

The rules, for a caller (a machine path is trusted code reporting what is there, and is held to neither, except
that one nested in a site-limited caller's request still keeps to that caller's sites):
  1. site scope: a site-limited caller writes only records of their sites (and what tagging counts as theirs
     before it is placed: tagwork.reach), or new ones; a write naming any other existing record is refused before
     anything is written, and so is one naming no record at all (it can't be told where it lands);
  2. what a command depends on (edit.command_affecting: a point's commandable markers, its command route, its write
     limits) is set or changed, and a limit taken away, only by an admin through the record editor's own path
     (`editor`). The write is made, compared with what the records held before, and put back whole if it did any
     of that (or moved a commandable point onto an equip with another route); then refused in plain words.

Every surface keeps its own earlier, friendlier refusal (tagchanges._check, bulk edit, templates, the CSV cells);
this is the rule, and what they all reach."""

from __future__ import annotations

import contextvars
import functools
from contextlib import contextmanager
from dataclasses import dataclass, field

MACHINES = {
    "source": "a Haystack or Niagara source's records, as its server has them",
    "connector": "a field connector's points, as its device reports them",
    "device": "a device's own reports (MQTT: Windrow's equip/tags, a point's messages)",
    "engine": "calcs, rules, jobs' own bookkeeping, weather, compaction: Baler's own records",
    "startup": "the install itself: its schema, its demo data, the command line",
}


KEEPS_SCOPE = frozenset({"engine", "startup", "test"})  # what reports device truth (source, connector, device) doesn't


class WriteRefused(ValueError):
    """A write the rules refuse; nothing it would have changed is in the graph."""


@dataclass(eq=False)
class Writer:
    name: str  # "caller", or a MACHINES name
    claims: dict | None = None
    editor: bool = False
    made: set = field(default_factory=set)  # records this caller made here: theirs to go on writing
    allowed: frozenset | None = None  # what a site-limited caller may write (filled when first needed)
    limited: bool | None = None
    devices: frozenset = frozenset()  # a site-limited caller's sites' own device names (_device_names)


CTX: contextvars.ContextVar[Writer | None] = contextvars.ContextVar("baler_writer", default=None)


@contextmanager
def caller(claims: dict | None):
    """Writes made for `claims` (a request: claims None until `require` names them, via `named`)."""
    tok = CTX.set(Writer("caller", claims))
    try:
        yield CTX.get()
    finally:
        CTX.reset(tok)


def named(claims: dict) -> None:
    """The request's caller is now known (app.require)."""
    w = CTX.get()
    if w is not None and w.name == "caller" and w.claims is None:
        w.claims, w.allowed, w.limited = claims, None, None


@contextmanager
def machine(name: str):
    """A named machine path (MACHINES). The engine's, inside a caller's request (a script a dashboard tile or a rule
    test runs for them), keeps that caller's sites; a source's, a connector's or a device's report is what the
    device holds, wherever its points are, whoever asked for it now (a poll an operator starts is the poll an
    admin configured)."""
    if name not in MACHINES:
        raise KeyError(f"not a machine path: {name}")
    parent = CTX.get()
    keeps = name in KEEPS_SCOPE and parent is not None
    w = Writer(name, parent.claims if keeps and parent.name == "caller" else None)
    if keeps:
        w.allowed, w.limited, w.made = parent.allowed, parent.limited, parent.made
    tok = CTX.set(w)
    try:
        yield w
    finally:
        CTX.reset(tok)


def machine_target(name: str, fn):
    """`fn` (a thread's target) run as machine path `name`: a new thread starts with no context of its own."""
    if name not in MACHINES:
        raise KeyError(f"not a machine path: {name}")

    @functools.wraps(fn)
    def run(*a, **k):
        with machine(name):
            return fn(*a, **k)
    return run


def as_machine(name: str):
    """A function whose graph writes are machine path `name`'s, however it is called (a thread, a request's
    "run now", the command line): what a source or a device reports about itself."""
    return functools.partial(machine_target, name)


@contextmanager
def editor():
    """The record editor's own write (POST and PATCH /records): the one path on which an admin changes what a
    command depends on."""
    w = CTX.get()
    prev = w.editor if w is not None else None
    if w is not None:
        w.editor = True
    try:
        yield
    finally:
        if w is not None:
            w.editor = prev


# ------------------------------------------------------------------ the check, under the store's write lock

class Guard:
    """Installed on the App's LocalStore (store.guard): `write` makes one update the rules allow, or none."""

    def __init__(self, app):
        self.app = app

    def _scope(self, w: Writer) -> None:
        if w.limited is not None:
            return
        from baler.single import access, tagwork

        sc = access.scope(self.app, w.claims)
        w.limited = access.limited(sc)
        if w.limited:
            w.allowed = frozenset(tagwork.reach(self.app, sc)) | frozenset(sc.members)
            w.devices = _device_names(self.app, sc)

    def write(self, store, sparql: str, named) -> None:
        import pyoxigraph as ox

        w = CTX.get()
        if w is None:
            raise WriteRefused("a graph write by no caller and no named machine path (write_guard.MACHINES): "
                               "refused; nothing was changed")
        if w.name == "caller" and w.claims is None:
            raise WriteRefused("a graph write before the caller is known: refused; nothing was changed")
        existing: set = set()
        if w.claims is not None:
            self._scope(w)
            if w.limited:
                if not named:
                    raise WriteRefused("this change doesn't name the records it changes, so it can't be kept to "
                                       "your sites: refused; nothing was changed")
                existing = {u for u in named if _exists(store, ox.NamedNode(u))}
                squat = sorted(u for u in named if u not in existing and u not in w.made and _reported(u, w.devices))
                out = sorted(existing - w.allowed - w.made)
                if out:
                    raise WriteRefused(f"{out[0]} is not on your sites"
                                       f"{f' (and {len(out) - 1} more)' if len(out) > 1 else ''}: "
                                       "refused; nothing was changed")
                if squat:
                    raise WriteRefused(f"{squat[0]} is a name another site's device gives its own points and "
                                       "equipment: a record made by it ahead of the device would be that device's "
                                       "when it reports; refused; nothing was changed")
        rule = w.name == "caller" and not (w.editor and (w.claims or {}).get("role") == "admin")
        if rule and not named:
            raise WriteRefused("this change doesn't name the records it changes, so what a command depends on "
                               "can't be checked: refused; nothing was changed")
        check = rule or bool(w.limited)
        before = _snap(store, named) if check else None
        store.store.update(sparql)
        if w.limited:
            w.made |= {u for u in named if u not in existing and _exists(store, ox.NamedNode(u))}
        if not check:
            return
        after = _snap(store, named)
        why = (_breach(store, named, before, after) if rule else None) \
            or (_renamed(before, after, existing) if w.limited else None)
        if why:
            for q in after - before:
                store.store.remove(q)
            for q in before - after:
                store.store.add(q)
            raise WriteRefused(why + "; nothing was changed")


def _exists(store, node) -> bool:
    """Anything in the graph says it: as a record of its own, or as what another record links to."""
    return next(iter(store.store.quads_for_pattern(node, None, None, None)), None) is not None \
        or next(iter(store.store.quads_for_pattern(None, None, node, None)), None) is not None


def _root() -> str:
    """The topic tree site devices publish under (mqtt._prefix of BALER_MQTT_TOPIC): `fbf/`."""
    import os

    return os.environ.get("BALER_MQTT_TOPIC", "fbf/#").split("#", 1)[0].split("+", 1)[0]


def _device_names(app, sc) -> frozenset:
    """The device site names a site-limited caller's sites answer to (tag_ingest._SiteGuard.mine, from the Site's
    side): a Site's windrowSite, and the name in a Site id urn:equip:haystack:<name>."""
    from baler import sparql_terms as sq
    from baler.store import HAYSTACK

    out = {s.rsplit(":", 1)[-1] for s in sc.sites if s.startswith("urn:equip:haystack:")}
    if sc.sites:
        rows = app.store.select(f"SELECT ?w WHERE {{ VALUES ?s {{ {sq.iris(sc.sites)} }} "
                                f"?s {sq.iri(HAYSTACK.windrowSite)} ?w }}")
        out |= {r["w"]["value"] for r in rows}
    return frozenset(out)


def _reported(uri: str, own: frozenset) -> bool:
    """A name a site's device gives its own records (tag_ingest: `<root><site>/...` topics' points and
    equipment), for a site other than the caller's own: made first by a caller, it would become that device's
    when the device reports it (equip/tags lists its points by name, and takes its equipment's id)."""
    root = _root()
    for kind in ("urn:point:", "urn:equip:", "urn:site:"):
        if root and uri.startswith(kind + root):
            return uri[len(kind + root):].split("/", 1)[0] not in own
    return False


def _renamed(before: set, after: set, existing) -> str | None:
    """A site-limited caller renamed a site: what tagging counts as a site's own before it is placed is the raw
    records its source names it by (tagbase.snapshot: src_site == the site's dis), so a site's name widens what
    a caller reaches; an admin's, or an unlimited caller's, edit."""
    from baler.store import HAYSTACK

    dis = str(HAYSTACK.dis)
    for u in sorted(existing):
        if not u.startswith("urn:site:"):
            continue
        was = {q.object for q in before if q.subject.value == u and q.predicate.value == dis}
        if was != {q.object for q in after if q.subject.value == u and q.predicate.value == dis}:
            return (f"{u}: a site's name is what its sources' raw records are matched to it by, so renaming it "
                    "changes what your sites reach: an admin's edit")
    return None


def _snap(store, named) -> set:
    import pyoxigraph as ox

    out = set()
    for u in named:
        n = ox.NamedNode(u)
        out.update(store.store.quads_for_pattern(n, None, None, None))
        out.update(store.store.quads_for_pattern(None, None, n, None))
    return out


def _tag(q) -> tuple[str, str] | None:
    """(tag, kind) when quad `q` is a command-affecting tag of its subject (edit.command_kind): a marker (hasTag
    "x") or a value tag (haystack:x, its unit, its time zone)."""
    import pyoxigraph as ox

    from baler.single import edit
    from baler.store import HAYSTACK, HTZ, HUNIT

    p = q.predicate.value
    if p == str(HAYSTACK.hasTag):
        name = q.object.value if isinstance(q.object, ox.Literal) else None
    else:
        name = next((p[len(ns):] for ns in (str(HAYSTACK), str(HUNIT), str(HTZ)) if p.startswith(ns)), None)
    kind = edit.command_kind(name)
    return (name, kind) if kind else None


def _equips(quads, pt: str) -> frozenset:
    from baler.store import BRICK

    return frozenset(q.object.value for q in quads if q.subject.value == pt and q.predicate.value == str(BRICK.isPointOf)) \
        | frozenset(q.subject.value for q in quads if q.object.value == pt and q.predicate.value == str(BRICK.hasPoint))


def _route(store, equips) -> frozenset:
    """Where commands to a point on `equips` go (writes._route): each equip's (windrowSite, windrowInstance)."""
    import pyoxigraph as ox

    from baler.store import HAYSTACK

    out = set()
    for e in equips:
        n = ox.NamedNode(e)
        got = tuple(next((q.object.value for q in store.store.quads_for_pattern(n, ox.NamedNode(str(HAYSTACK[t])), None,
                                                                                  None)), None)
                    for t in ("windrowSite", "windrowInstance"))
        if got != (None, None):
            out.add(got)
    return frozenset(out)


def _breach(store, named, before: set, after: set) -> str | None:
    """Why the write did what only the record editor's admin may, or None."""
    from baler.single import edit

    def cmd(quads, kinds=("marker", "route", "limit")):
        return {q: t for q in quads if (t := _tag(q)) and t[1] in kinds}

    gained = cmd(after - before)
    if gained:
        names = ", ".join(sorted({t[0] for t in gained.values()}))
        return edit.command_refusal(names, f"{min(q.subject.value for q in gained)}: ")
    lost = cmd(before - after, ("limit",))  # taken off, or gone with its record: either way the admin's limit is gone
    if lost:
        names = ", ".join(sorted({t[0] for t in lost.values()}))
        return edit.command_refusal(names, f"{min(q.subject.value for q in lost)}: ", removing=True)
    for pt in sorted(u for u in named if u.startswith("urn:point:")):
        if not any(q.subject.value == pt and t[1] == "marker" for q, t in cmd(after, ("marker",)).items()):
            continue
        was, now = _equips(before, pt), _equips(after, pt)
        if was != now:
            route = _route(store, now)
            if route and route != _route(store, was):
                return (f"{pt}: moving a commandable point onto an equip with another command route would change "
                        f"where its commands go: a command route is {edit._EDITOR} (take writable off, move it, "
                        "and an admin sets it again)")
    return None
