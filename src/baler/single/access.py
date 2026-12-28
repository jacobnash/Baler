"""
Per-site access (item 8a, part 2): a viewer or operator may be limited to some sites.

A user's sites are graph Site records (`users.sites`, a JSON list of their URIs; NULL means every site,
as before this existed, and an empty list means none; an admin or a device may have a list from when they were
limited: it is not read until they are a viewer or operator again). A request never says "every site" by leaving the list
empty or null: it sends EVERY_SITE (#593). What a site holds is what it reaches in the graph the way a Haystack `siteRef`
does (hisquery.SITE_MEMBER: hasPart, hasPoint, and what a member feeds), so records imported from
Haystack, mapped from Windrow and computed by calcs (an output hangs off its target by hasPoint) all
belong to the site their target does. A record that belongs to no site is outside every limited user's
reach.

Who is limited: viewers and operators with sites set, and API keys. A key reaches the sites it was given when it
was made, and of those only what its user reaches (looked up at each request, so narrowing the user narrows the
key at once); one made before keys recorded their sites (#596) keeps its user's, or every site. Admins are never
limited: they manage users and code, whose reach is the whole install anyway.

What a limited user is told about the rest: nothing. A record of another site reads as missing (404 or
left out of a list), never as forbidden by name. Routes that hold the whole install's plumbing or
unfiltered code output (Windrow connections, jobs) are refused to a limited user with a 403 that names
nothing (REFUSED below).

The decision for every route a viewer or operator can call is ROUTES; tests/test_single_site_access.py
checks that every such route is in it, and walks them with a two-site install.
"""

from __future__ import annotations

import json
import threading
from collections import OrderedDict
from dataclasses import dataclass, field

from baler import haystack_api as ha
from baler import sparql_terms as sq
from baler.scope import EVERYTHING, Scope

_BRICK = "https://brickschema.org/schema/Brick#"
SITE_CLASS = _BRICK + "Site"
# hisquery.SITE_MEMBER with its prefix spelled out
MEMBER = f"(<{_BRICK}hasPart>|^<{_BRICK}feeds>|<{_BRICK}hasPoint>)+"
EVERY_SITE = "all"  # what a request sends as `sites` to give every site
REFUSED_MESSAGE = "not available to an account limited to some sites"


def to_uri(ref_or_uri: str) -> str:
    """`@urn:...`, a Haystack ref id (`~2F` escapes) or a plain URI -> the URI."""
    return ha.ref_to_uri(str(ref_or_uri).strip().lstrip("@"))


@dataclass(frozen=True, eq=False)
class SiteScope(Scope):
    """baler.scope.Scope for a site-limited caller: the sites' URIs and everything they reach. Haystack reads
    use `sparql` (in the query, so a filter's path hop can't test another site's tags) and `allows`."""

    sites: tuple = ()
    members: frozenset = field(default_factory=frozenset)

    @property
    def unrestricted(self) -> bool:
        return False

    @property
    def site_refs(self) -> list[str]:
        """The sites as Haystack ref ids (no "@"): how faults, KPIs, energy and the calendar name a site."""
        return [ha.uri_to_ref(s) for s in self.sites]

    def allows(self, uri) -> bool:
        if not uri:
            return False
        u = str(uri)
        if u.startswith("urn:baler:dict:"):  # a nested Dict value: only reachable from a record in scope
            return True
        if not u.startswith("urn:"):
            u = to_uri(u)
        return u in self.members

    def allows_site(self, ref) -> bool:
        return bool(ref) and to_uri(ref) in self.sites

    def filter(self, uris):
        return [u for u in uris if self.allows(u)]

    def sparql(self, var: str) -> str:
        if not self.sites:
            return "false"
        v = sq.local(var)
        k = sq.local(f"{var}_site")
        # zero or more steps: the site itself, or what it reaches
        return (f'STRSTARTS(STR(?{v}), "urn:baler:dict:") || '
                f"EXISTS {{ VALUES ?{k} {{ {sq.iris(self.sites)} }} ?{k} {sq.fragment('(' + MEMBER + ')?')} ?{v} }}")


_cache: OrderedDict = OrderedDict()
_cache_lock = threading.Lock()


def _members(app, sites: tuple) -> frozenset:
    """Every URI the sites reach, sites included; cached until the graph next changes."""
    key = (id(app.store), app.store.generation, sites)
    with _cache_lock:
        if key in _cache:
            _cache.move_to_end(key)
            return _cache[key]
    out = set()
    if sites:
        rows = app.store.select(f"SELECT DISTINCT ?s ?m WHERE {{ VALUES ?s {{ {sq.iris(sites)} }} ?s a {sq.iri(SITE_CLASS)} . "
                                f"OPTIONAL {{ ?s {sq.fragment(MEMBER)} ?m }} }}")
        for r in rows:
            out.add(r["s"]["value"])
            if r.get("m") and r["m"].get("type") == "uri":
                out.add(r["m"]["value"])
    got = frozenset(out)
    with _cache_lock:
        _cache[key] = got
        while len(_cache) > 16:
            _cache.popitem(last=False)
    return got


def _row_sites(raw) -> tuple | None:
    if raw is None:
        return None
    try:
        got = json.loads(raw)
    except ValueError:
        return ()  # unreadable: nothing, not everything
    return tuple(sorted(str(s) for s in got)) if isinstance(got, list) else ()


def key_sites(role: str, given: str | None, user_id: str | None, user_role: str | None,
              user_sites: str | None) -> tuple | None:
    """The sites an API key reaches, from its row and its user's: those it was given that its user reaches too.
    None is every site."""
    if role == "admin":
        return None
    own = None if given is None or given == json.dumps(EVERY_SITE) else _row_sites(given)
    if user_id is None or user_role == "admin":
        return own
    theirs = _row_sites(user_sites) if user_role else ()  # no such user any more: nothing
    if own is None or theirs is None:
        return theirs if own is None else own
    return tuple(s for s in own if s in theirs)


def caller_sites(app, claims: dict | None) -> tuple | None:
    """The sites a caller is limited to, or None for every site (admins, unlimited users, no caller)."""
    if not claims or claims.get("role") == "admin":
        return None
    with app.pool.connection() as conn:
        if claims.get("kind") == "api_key":
            row = conn.execute("SELECT k.role, k.sites, k.user_id, u.role, u.sites FROM api_keys k "
                               "LEFT JOIN users u ON u.id = k.user_id WHERE k.jti = ?", (claims.get("jti"),)).fetchone()
            return key_sites(*row) if row else None  # no such key: refused before this (accounts.revoked)
        row = conn.execute("SELECT sites, role FROM users WHERE id = ?", (claims.get("sub"),)).fetchone()
    if row is None or row[1] == "admin":
        return None
    return _row_sites(row[0])


def scope(app, claims: dict | None) -> Scope:
    """EVERYTHING, or the caller's SiteScope."""
    sites = caller_sites(app, claims)
    if sites is None:
        return EVERYTHING
    return SiteScope(prefixes=(), sites=sites, members=_members(app, sites))


def limited(sc) -> bool:
    return isinstance(sc, SiteScope)


class NotFound(LookupError):
    """A record outside the caller's sites, said exactly as a record that doesn't exist is (a 404)."""


def narrow_sites(sc, requested: list | None) -> list | None:
    """The site refs a request may cover: what it asked for (None: every site) within the caller's sites. A site
    outside them is NotFound, as an unknown one is. Never empty for a limited caller: one with no site (an empty
    or unreadable users.sites) is NotFound too."""
    if not limited(sc):
        return requested
    if not sc.site_refs:  # fail closed: a limited caller with no sites reaches nothing, never every site
        raise NotFound("no such site")
    if not requested:
        return sc.site_refs
    for r in requested:
        if not sc.allows_site(r):
            raise NotFound(f"no such site: {str(r).lstrip('@')}")
    return [str(r).lstrip("@") for r in requested]


def narrow_records(sc, requested: list | None) -> list | None:
    """Equip or point refs a request names, each within the caller's sites (else NotFound)."""
    if not limited(sc) or not requested:
        return requested
    for r in requested:
        if not sc.allows(to_uri(r)):
            raise NotFound(f"no such record: {str(r).lstrip('@')}")
    return requested


def check_sites(app, sites) -> list[str] | None:
    """A user's sites as an admin sends them: EVERY_SITE, or a list of existing Site records, by ref or URI.
    Returns what users.sites holds: None for every site, else their URIs, sorted and unique. Raises ValueError
    naming one that isn't a site, and for null or an empty list: neither says every site (#593)."""
    if sites == EVERY_SITE:
        return None
    if not isinstance(sites, list) or not all(isinstance(s, str) and s.strip() for s in sites):
        raise ValueError(f'sites must be a list of site ids, or "{EVERY_SITE}" for every site')
    uris = sorted({to_uri(s) for s in sites})
    if not uris:
        raise ValueError(f'sites must name at least one site, or be "{EVERY_SITE}" for every site; '
                         "to take all access away, disable the account")
    if len(uris) > 1000:
        raise ValueError("at most 1000 sites")
    if uris:
        bad = next((u for u in uris if not sq.is_iri(u)), None)
        if bad is not None:
            raise ValueError(f"not a site: {bad[:80]}")
        rows = app.store.select(f"SELECT ?s WHERE {{ VALUES ?s {{ {sq.iris(uris)} }} ?s a {sq.iri(SITE_CLASS)} }}")
        found = {r["s"]["value"] for r in rows}
        missing = [u for u in uris if u not in found]
        if missing:
            raise ValueError(f"not a site: {missing[0]}")
    return uris


def the_sites(app, sc, refs) -> list[str]:
    """The URIs of the sites a request names (refs or URIs), each one the caller reaches: NotFound otherwise, for one
    that is not there in the same words as for one elsewhere."""
    if not isinstance(refs, list) or not refs or not all(isinstance(r, str) and r.strip() for r in refs):
        raise NotFound("no such site")
    if limited(sc) and not all(sc.allows_site(r) for r in refs):
        raise NotFound("no such site")
    try:
        return check_sites(app, refs)
    except ValueError:
        raise NotFound("no such site") from None


def sites_to_give(app, claims: dict, req: dict) -> list[str] | None:
    """The sites a new key is given: `sites` as check_sites reads it, never more than its creator's own. Left out,
    the creator's own."""
    mine = caller_sites(app, claims)
    if "sites" not in req:
        return None if mine is None else list(mine)
    asked = check_sites(app, req["sites"])
    if mine is not None and (asked is None or set(asked) - set(mine)):
        raise ValueError("a key can't reach a site its creator can't")
    return asked


def all_sites(app) -> list[dict]:
    """Every site, {id (ref), uri, dis}, for the Users view's choice."""
    out = []
    for r in app.backend.read_filter("site", None):
        ref = r["id"].id
        out.append({"id": ref, "uri": to_uri(ref), "dis": str(r.get("dis") or ref)})
    return sorted(out, key=lambda x: x["dis"].lower())


# ------------------------------------------------------------------ the decision, route by route
# Every route a viewer or operator may call (admin-only routes need none: admins are never limited). "scoped":
# the handler limits what it reads and changes to the caller's sites (a record elsewhere is a 404 or left out);
# "global": it holds nothing of any site (definitions, vocabularies, the caller's own account); "refused": the
# whole install's plumbing or output no site filter can reach, a 403 that names nothing (checked before the
# handler runs, in app.Handler._route). todo/access-item8.md has the reasons.
SCOPED, GLOBAL, REFUSED_KIND = "scoped", "global", "refused"
ROUTES = {
    # history and ingest
    ("GET", "/ingest/history"): SCOPED,
    ("POST", "/ingest"): SCOPED,
    ("POST", "/ingest/ingest"): SCOPED,
    # alarms, faults, mutes, analysis
    ("GET", "/alarms"): SCOPED,
    ("POST", "/alarms/{n}/ack"): SCOPED,
    ("POST", "/periods/{n}/mute"): SCOPED,
    ("GET", "/faults"): SCOPED,
    # findings: each belongs to its site; another site's reads as missing
    ("GET", "/findings"): SCOPED,
    ("POST", "/findings"): SCOPED,
    ("GET", "/findings/{n}"): SCOPED,
    ("PATCH", "/findings/{n}"): SCOPED,
    ("POST", "/findings/{n}/(ack|assign|fixed|verify|wontfix|reopen|snooze|unsnooze|recompute)"): SCOPED,
    ("POST", "/findings/{n}/send"): SCOPED,
    ("GET", "/findings/{n}/links"): SCOPED,
    ("GET", "/findings/{n}/links/{n}/message"): SCOPED,  # #479: a working link shown again
    ("POST", "/findings/{n}/links/{n}/revoke"): SCOPED,
    ("GET", "/findings/export.xlsx"): SCOPED,
    ("GET", "/findings/export.pdf"): SCOPED,
    ("GET", "/findings/logo"): GLOBAL,  # the firm's logo: no site's data
    # the hand-off link: no sign-in, so no site scope applies; GLOBAL here only says no caller's sites are read.
    # It does show one site's finding: the one its token (256 bits, hashed at rest, expiring, revocable) was
    # issued for, to whoever holds it. From outside the building network the setting repair_links
    # decides: refused (the default), sent to sign in, or the same page (findings_handoff)
    ("GET", "/f/{id}"): GLOBAL,
    ("POST", "/f/{id}/ack"): GLOBAL,
    ("POST", "/f/{id}/fixed"): GLOBAL,
    # the morning view and the shift notes: one site's, a limited user's own sites only
    ("GET", "/morning"): SCOPED,
    ("GET", "/morning/notes"): SCOPED,
    ("POST", "/morning/notes"): SCOPED,
    ("POST", "/morning/notes/{n}/dismiss"): SCOPED,
    ("GET", "/analysis/oscillation"): SCOPED,
    ("GET", "/analysis/cycling"): SCOPED,
    # rules and code: definitions, written by admins, holding no site's data
    ("GET", "/rules"): GLOBAL,
    ("GET", "/rules/library"): GLOBAL,
    ("GET", "/rules/packs"): REFUSED_KIND,  # counts of what each pack would cover, over every site
    ("GET", "/script/functions"): GLOBAL,
    ("GET", "/jobs"): REFUSED_KIND,  # a job is admin code over the whole install; its runs say what it found
    ("GET", "/jobs/{id}/runs"): REFUSED_KIND,
    # calcs: the definitions are shared, their targets, outputs and explanations are per site
    ("GET", "/calcs"): SCOPED,
    ("GET", "/calcs/(untracked|storage|deleted|audit|capacity|hints)"): SCOPED,
    ("GET", "/calcs/{n}"): SCOPED,
    ("GET", "/calcs/{n}/(versions|diff|params|params/audit|explain|quality|audit|runs)"): SCOPED,
    ("GET", "/calcs/{n}/versions/{n}"): SCOPED,
    ("GET", "/calcs/library"): SCOPED,
    ("GET", "/settings"): GLOBAL,
    # records
    ("POST", "/records"): SCOPED,
    ("PATCH", "/records"): SCOPED,
    ("POST", "/records/bulk"): SCOPED,
    ("GET", "/history/loads"): SCOPED,
    ("GET", "/points/list"): SCOPED,
    ("POST", "/points/list"): SCOPED,
    ("POST", "/points/list/match"): SCOPED,
    ("GET", "/records/edits"): SCOPED,
    ("GET", "/records/search"): SCOPED,
    ("GET", "/records/units"): GLOBAL,
    ("GET", "/records/summary"): SCOPED,
    ("GET", "/records/faults"): SCOPED,
    ("POST", "/records/copy-site"): SCOPED,  # makes a site: refused to a limited account, as POST /records is
    ("GET", "/contacts"): SCOPED,
    ("POST", "/contacts"): SCOPED,
    ("DELETE", "/contacts/{n}"): SCOPED,
    ("GET", "/site-groups"): SCOPED,
    ("POST", "/site-groups"): SCOPED,
    ("DELETE", "/site-groups/{n}"): SCOPED,
    ("GET", "/inspections"): SCOPED,
    ("POST", "/inspections"): SCOPED,
    ("POST", "/inspections/{n}/done"): SCOPED,
    ("GET", "/records/templates"): GLOBAL,
    ("POST", "/records/templates"): GLOBAL,
    ("DELETE", "/records/templates/{id}"): GLOBAL,
    ("POST", "/records/from-template"): SCOPED,
    # weather, calendar, energy, KPIs and the portfolio
    ("GET", "/weather"): SCOPED,
    ("GET", "/weather/site"): SCOPED,
    ("GET", "/calendar"): SCOPED,
    ("POST", "/calendar"): SCOPED,
    ("DELETE", "/calendar/{n}"): SCOPED,
    ("GET", "/energy"): SCOPED,
    ("GET", "/energy/(tariffs|baseline)"): SCOPED,
    ("GET", "/energy/open"): SCOPED,
    ("GET", "/energy/compare"): SCOPED,
    ("GET", "/energy/budget"): SCOPED,
    ("GET", "/energy/shutdown"): SCOPED,
    ("GET", "/energy/measured"): SCOPED,
    ("GET", "/reports/committee"): SCOPED,
    ("GET", "/reports/savings"): SCOPED,
    ("GET", "/evidence"): SCOPED,
    ("GET", "/evidence/report"): SCOPED,
    ("POST", "/evidence/notes"): SCOPED,
    ("GET", "/export/readings.csv"): SCOPED,
    ("GET", "/kpis"): SCOPED,
    ("GET", "/kpis/peak"): SCOPED,
    # dashboards and reports
    ("GET", "/dashboards"): SCOPED,
    ("GET", "/dashboards/_/(choices|kpis)"): SCOPED,
    ("GET", "/dashboards/{id}"): SCOPED,
    ("GET", "/dashboards/{id}/(data|report)"): SCOPED,
    ("POST", "/dashboards"): SCOPED,
    ("POST", "/dashboards/{id}/send"): SCOPED,
    ("DELETE", "/dashboards/{id}"): SCOPED,
    # writes and schedules
    ("POST", "/writes"): SCOPED,
    ("GET", "/writes"): SCOPED,
    ("GET", "/writes/(sites|active|audit)"): SCOPED,
    ("GET", "/writes/in-hand"): SCOPED,
    ("GET", "/schedules"): SCOPED,
    ("GET", "/schedules/writes"): SCOPED,
    ("POST", "/schedules"): SCOPED,
    ("POST", "/schedules/revert"): SCOPED,
    # tagging
    ("GET", "/tagging/sites"): SCOPED,
    ("GET", "/tagging/point"): SCOPED,
    ("GET", "/tagging/workbench"): SCOPED,       # the suggestion engine (tagsuggest): one of the caller's sites
    ("GET", "/tagging/equip"): SCOPED,
    ("POST", "/tagging/suggestions/reject"): SCOPED,  # a suggestion on another site reads as missing
    ("GET", "/tagging/picklist"): GLOBAL,
    ("GET", "/tagging/templates"): GLOBAL,
    ("POST", "/tagging/preview"): SCOPED,
    ("GET", "/tagging/changes"): REFUSED_KIND,  # the install's change log: titles and counts from every site
    ("GET", "/tagging/export"): REFUSED_KIND,
    ("GET", "/tagging/validate"): SCOPED,
    ("GET", "/tagging/import-report"): REFUSED_KIND,  # what each source brought in, install-wide
    ("GET", "/tagging/export-model"): SCOPED,
    ("POST", "/tagging/pattern"): SCOPED,
    ("POST", "/tagging/like"): SCOPED,
    ("POST", "/tagging/apply"): SCOPED,
    ("POST", "/tagging/undo"): REFUSED_KIND,
    ("POST", "/tagging/reapply"): REFUSED_KIND,
    ("GET", "/tagging/equips"): SCOPED,
    ("GET", "/tagging/saved-templates"): GLOBAL,
    ("GET", "/tagging/csv"): SCOPED,
    ("POST", "/tagging/equips-from-pattern"): SCOPED,
    ("POST", "/tagging/move"): SCOPED,
    ("POST", "/tagging/saved-templates"): GLOBAL,
    ("POST", "/tagging/template-apply"): SCOPED,
    ("POST", "/tagging/refs-table"): SCOPED,
    ("POST", "/tagging/csv"): SCOPED,
    # connectors: the install's field plumbing (Windrow, polled sources), not one site's
    ("GET", "/connectors"): REFUSED_KIND,
    ("GET", "/connectors/bacnet/api/status"): REFUSED_KIND,
    ("GET", "/connectors/bacnet/api/bacnet/network"): REFUSED_KIND,
    ("GET", "/connectors/bacnet/api/connections"): REFUSED_KIND,
    ("GET", "/connectors/bacnet/api/connections/{id}/alarms"): REFUSED_KIND,
    ("GET", "/connectors/bacnet/api/connections/{id}/schedules"): REFUSED_KIND,
    ("GET", "/connectors/bacnet/api/devices"): REFUSED_KIND,
    ("GET", "/connectors/bacnet/api/jobs"): REFUSED_KIND,
    ("GET", "/connectors/bacnet/api/jobs/{id}"): REFUSED_KIND,
    ("GET", "/connectors/bacnet/api/announced"): REFUSED_KIND,
    ("GET", "/connectors/bacnet/api/modbus/connections"): REFUSED_KIND,
    ("POST", "/connectors/bacnet/retry/{id}"): REFUSED_KIND,
    ("GET", "/connectors/audit"): REFUSED_KIND,
    ("POST", "/connectors/map"): REFUSED_KIND,
    ("GET", "/connectors/sources"): REFUSED_KIND,
    ("POST", "/connectors/sources/{id}/(poll|browse|pin)"): REFUSED_KIND,
    # the caller's own account, the pages, liveness
    ("GET", "/auth/me"): GLOBAL,
    ("POST", "/auth/logout"): GLOBAL,
    ("POST", "/auth/password"): GLOBAL,
    ("GET", "/auth/setup"): GLOBAL,
    ("POST", "/auth/setup"): GLOBAL,
    ("POST", "/auth/login"): GLOBAL,
    ("GET", "/ui/.*"): GLOBAL,
    ("GET", "/ui"): GLOBAL,
    ("GET", "/health"): GLOBAL,  # public: counts only
    ("GET", "/docs/api"): GLOBAL,  # public: the API reference, no data
    ("GET", "/docs/api.json"): GLOBAL,
}
REFUSED = frozenset(k for k, v in ROUTES.items() if v == REFUSED_KIND)
