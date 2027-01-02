"""Hand edits to records over HTTP, as compose's ingest_api serves them
(Baler#19, #24), plus what the single node's editor needs on top:

    POST   /records                  create a site, equip or point
    PATCH  /records                  edit one (dis, brickClass, set, remove)
    DELETE /records?id=[&cascade=1]  remove one (dry=1: only count what is under it); an equip's points or a site's equips and points
                                     go too with cascade=1 (without it, 409 and the count)
    POST   /records/bulk             the same edit on every match of a filter (or a list of ids); dry_run counts
    GET    /records/edits?id=        a record's edit history, newest first
    GET    /records/search?q=        records by the words in their names; none: points of that kind, by their tags
    GET    /records/units            the unit names a number may be followed by, in tags typed as text
    GET    /records/templates        equipment templates: built in, and saved from an existing equip
    POST   /records/templates        save one from an equip {from: id, name}
    DELETE /records/templates/<id>
    POST   /records/from-template    stamp an equip and its points {template, site, key, dis}

Operators and admins only; every change is logged in `record_edits` with
who made it. The graph work is baler.record_edit's, shared with compose."""

from __future__ import annotations

import json
import re
import threading
import time
import unicodedata
import uuid

from baler import haystack_api as ha
from baler import hisquery as _hq  # record ids into filters: _hq.ref
from baler import record_edit
from baler.single import ranges, write_guard

BULK_MAX = 10000
_LOCKS = threading.Lock()

# What a command depends on: the one rule (command_affecting) for three kinds of tag.
#   marker: what makes a point commandable, whatever it is called: writable (what writes.py commands),
#           bacnetCommandable (tagbase reads it as writable), and the rest of the family (writeable, obixWritable,
#           write*, bacnetWrite*, bacnetPriority*);
#   route:  where its commands go: windrowSite and windrowInstance (writes._route reads them off the point's equip;
#           a site's windrowSite names its device site);
#   limit:  what a command may send: minVal, maxVal and enum (writes.check_value reads them off the stored point).
# Such a tag is SET or CHANGED only by an admin, through the record editor (POST and PATCH /records, one record at a
# time, in the administration audit). Every other path that writes record tags (tagging change sets and everything
# made of them: templates, patterns, look-alikes, CSV and session files, undo; bulk edits; equipment templates; the
# connector's map; a script) refuses it in these words. Taking a marker or a route away is allowed wherever taking
# a tag away is (the point can then be commanded less, or not at all); taking a limit away widens what a command
# may send, so it is the admin's too (command_removal_refused). An undo that would put one back, or take a limit
# away, is refused the same way; so is a tagging move of a commandable point onto an equip with another route.
# What a device reports about itself is its own: a Windrow connection's equip/tags (its route), a point's own
# messages and a field connector's metadata (writable, limits, states); a Haystack source keeps its points' marker
# and limits but never their route (pull.py).
_COMMANDING = re.compile(r"(?i)commandable|writable|writeable|^write|^bacnet(write|priority)")
ROUTE_TAGS = ("windrowSite", "windrowInstance")
LIMIT_TAGS = ("minVal", "maxVal", "enum")
_ROUTE_LOWER = {t.lower() for t in ROUTE_TAGS}
_LIMIT_LOWER = {t.lower() for t in LIMIT_TAGS}
_EDITOR = "an admin edit in the record editor"
COMMAND_REFUSAL = f"what a command can reach and send is {_EDITOR}"
_WORDS = {"marker": ("would make a point commandable", f"making a point writable is {_EDITOR}"),
          "route": ("would change where a point's commands go", f"a command route is {_EDITOR}"),
          "limit": ("would change what a command may send", f"a write limit is {_EDITOR}")}
AUDIT_EVENTS = {"marker": "command marker set", "route": "command route changed", "limit": "command limit changed"}


def command_kind(tag) -> str | None:
    """marker, route or limit (see above): what a command depends on; None for any other tag."""
    if not isinstance(tag, str):
        return None
    if _COMMANDING.search(tag):
        return "marker"
    if tag.lower() in _ROUTE_LOWER:
        return "route"
    if tag.lower() in _LIMIT_LOWER:
        return "limit"
    return None


def command_affecting(tag) -> bool:
    """Whether a command depends on `tag` (command_kind): set or changed only through the admin record editor."""
    return command_kind(tag) is not None


def command_removal_refused(tag) -> bool:
    """Whether taking `tag` away is the admin's too: a limit (it widens what a command may send)."""
    return command_kind(tag) == "limit"


def command_refusal(tags: str, where: str = "", removing: bool = False) -> str:
    """The plain words every path but the record editor refuses a command-affecting tag with (`tags`: one name,
    or several joined by ", ")."""
    kinds = list(dict.fromkeys(k for k in map(command_kind, tags.split(", ")) if k)) or ["marker"]
    if removing:
        what = "taking " + tags + " away would widen what a command may send"
    else:
        what = tags + " " + "; ".join(_WORDS[k][0] for k in kinds)
    return f"{where}{what}: {'; '.join(_WORDS[k][1] for k in kinds)} (an admin, one point at a time)"


def command_tags(tags) -> list[str]:
    """The command-affecting tags among `tags` (a dict's keys or a list of names), sorted."""
    return sorted(t for t in (tags or ()) if command_affecting(t))


def command_removals(tags) -> list[str]:
    """The tags among `tags` (names being taken away) whose removal is refused (command_removal_refused), sorted."""
    return sorted(t for t in (tags or ()) if command_removal_refused(t))


def lock(app) -> threading.RLock:
    """The node's one record-write lock: the record editor and tagging change sets (apply, undo) write
    under it, so a change set's before/after and undo's check-then-revert see no other edit in between."""
    with _LOCKS:
        if getattr(app, "record_lock", None) is None:
            app.record_lock = threading.RLock()
        return app.record_lock


def _uri(ref) -> str | None:
    """A record id as the API shows it (`@urn:point:a~2Fb`) or a plain URI."""
    if not isinstance(ref, str) or not ref.lstrip("@").startswith("urn:"):
        return None
    uri = ha.ref_to_uri(ref)
    return uri if record_edit.is_iri(uri) else None


def _who(app, claims: dict) -> str | None:
    """The editor's email (an API key: 'API key "<name>"'; a device: its name; else the subject)."""
    if claims.get("email"):
        return claims["email"]
    if claims.get("kind") == "api_key":  # acceptance: the audit named a key by its id (4fd5c3a1-...)
        try:
            got = app.accounts.api_key_label(claims.get("sub"), claims.get("jti"))
        except Exception:  # noqa: BLE001 - the name is a nicety; the id still names it
            got = None
        if got:
            return got
    try:
        u = app.accounts.get_user(claims.get("sub"))
    except Exception:  # noqa: BLE001 - a key or device subject isn't a user
        u = None
    return (u or {}).get("email") or claims.get("name") or claims.get("sub")


def _log(app, uri: str, action: str, claims: dict, detail: dict) -> None:
    detail = {**detail, "by": _who(app, claims)}
    with app.pool.connection() as conn:
        conn.execute("INSERT INTO record_edits (ts, entity_uri, action, user_sub, detail) VALUES (?, ?, ?, ?, ?)",
                     (time.time(), uri, action, claims.get("sub"), json.dumps(detail, default=str)))


def _command_audit(h, app, claims: dict, uri: str, after: dict, before: dict | None = None) -> None:
    """The record editor changed what a command depends on: in the administration audit (GET /auth/changes) with
    who by name, from where, which record and which tags (before and after; a limit taken away is after None),
    one row per kind (AUDIT_EVENTS), beside its record_edits row."""
    from baler.single.accounts import client_ip

    for kind, event in AUDIT_EVENTS.items():
        tags = {t: v for t, v in after.items() if command_kind(t) == kind}
        if tags:
            app.accounts.record(_who(app, claims), client_ip(h), event, uri,
                                {t: (before or {}).get(t) for t in tags} if before is not None else None, tags)


def _command_guard(h, claims: dict, tags, removes=None) -> list[str] | None:
    """The command-affecting tags `tags` sets and the limits `removes` takes away, when the caller may (an admin);
    None after a 400 or 403 (sent)."""
    from baler.single.app import send_json

    if tags and not isinstance(tags, dict):  # {tag: value} only: pairs or a list would pass unread
        send_json(h, 400, {"error": "tags go as {tag: value}; nothing was changed"})
        return None
    if removes and not isinstance(removes, list):
        send_json(h, 400, {"error": "remove is [tag, ...]; nothing was changed"})
        return None
    from baler.single import clinical

    bad = clinical.check_value(tags)  # #408: the room a unit serves is one of the room types, or no tag
    if bad:
        send_json(h, 400, {"error": bad + "; nothing was changed"})
        return None
    got, gone = command_tags(tags or {}), command_removals(removes or [])
    if (got or gone) and claims.get("role") != "admin":
        send_json(h, 403, {"error": command_refusal(", ".join(got)) if got else
                           command_refusal(", ".join(gone), removing=True)})
        return None
    return got + [t for t in gone if t not in got]


def children(app, uri: str) -> list[str]:
    """The records under `uri`: an equip's points, a site's equips and points."""
    ref = "@" + ha.uri_to_ref(uri)
    recs = app.backend.read_filter(f"equipRef=={ref} or siteRef=={ref}", BULK_MAX)
    return [u for u in (ha.ref_to_uri("@" + r["id"].id) for r in recs) if u != uri]


def forget(app, uris: list[str]) -> dict:
    """Drop what points at deleted records by id outside the graph: dashboard
    scopes, tariff and weather assignments, baseline limits, pull checkpoints; open alarms on
    them are cleared. The graph side (Ref tags, brickHasPart) goes with
    record_edit.delete_record. Returns the counts, for the log and the tests."""
    gone = set(uris)
    hit = {"dashboards": 0, "site_tariffs": 0, "baseline_limits": 0, "occupancy_records": 0, "site_budgets": 0, "weather_sites": 0, "checkpoints": 0, "alarms": 0, "planned_points": 0, "history_loads": 0}
    now = time.time()
    with app.pool.connection() as conn, conn.transaction():
        for did, scope in conn.execute("SELECT id, scope FROM dashboards").fetchall():
            sc = json.loads(scope or "{}")
            kept = {k: [x for x in (sc.get(k) or []) if ha.ref_to_uri(str(x)) not in gone] for k in ("sites", "equips")}
            if kept != {k: sc.get(k) or [] for k in ("sites", "equips")}:
                conn.execute("UPDATE dashboards SET scope = ? WHERE id = ?", (json.dumps(kept), did))
                hit["dashboards"] += 1
        for table, col in (("site_tariffs", "site_ref"), ("baseline_limits", "site_ref"), ("occupancy_records", "site_ref"), ("site_budgets", "site_ref"), ("weather_sites", "site_uri")):
            for (v,) in conn.execute(f"SELECT {col} FROM {table}").fetchall():
                if ha.ref_to_uri(str(v)) in gone:
                    conn.execute(f"DELETE FROM {table} WHERE {col} = ?", (v,))
                    hit[table] += 1
        for table, col in (("planned_points", "uri"), ("planned_points", "equip_uri"), ("history_loads", "point_uri")):
            # #628: a points list's plan and a history file's loads of a deleted record go with it
            # one pass over each table however many records go (these columns have no index)
            if conn.execute("SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = ?", (table,)).fetchone():
                conn.execute("CREATE TEMP TABLE IF NOT EXISTS forget_gone (u TEXT PRIMARY KEY)")
                conn.execute("DELETE FROM forget_gone")
                conn.executemany("INSERT OR IGNORE INTO forget_gone (u) VALUES (?)", [(u,) for u in gone])
                hit[table] += conn.execute(f"DELETE FROM {table} WHERE {col} IN (SELECT u FROM forget_gone)").rowcount
                conn.execute("DELETE FROM forget_gone")
        for u in gone:
            hit["checkpoints"] += conn.execute("DELETE FROM haystack_pull_checkpoint WHERE point_uri = ?", (u,)).rowcount
            hit["alarms"] += conn.execute("UPDATE alarms SET cleared_at = ? WHERE point_uri = ? AND cleared_at IS NULL",
                                          (now, u)).rowcount
    return hit


def _slug(text: str) -> str:
    return re.sub(r"[^a-z0-9]+", "-", str(text).lower()).strip("-") or "x"


# ------------------------------------------------------------ search

SEARCH_MAX = 500


def _fold(text) -> str:
    return unicodedata.normalize("NFKC", str(text)).casefold()  # CO₂ is found by co2


def search(app, text: str, sc) -> dict:
    """The caller's records whose name holds every word of `text`, in any order and case, a part of a word counting
    (#410). With none, the points and equipment tagged as the kind the words name. {rows, more,
    by: "name" or "kind", none}: `none` says what was looked through when there is nothing, naming only sites in the caller's scope `sc`."""
    import openhay as oh

    from baler.single import access
    from baler.single import tagvocab as tv

    words = list(dict.fromkeys(_fold(text).split()))[:tv.ASKED_WORDS]  # each is looked for in every record
    recs = app.backend.read_filter("id", None)
    if access.limited(sc):
        recs = [r for r in recs if sc.allows(ha.ref_to_uri(r["id"].id))]
    # "meters" finds "Meter 1"
    forms = [(w, w[:-1]) if len(w) > 3 and w.endswith("s") else (w,) for w in words]

    def named(r) -> bool:
        name = _fold(f"{r.get('dis') or ''} {r.get('navName') or ''}")
        return all(any(x in name for x in f) for f in forms)

    by, hits = "name", [r for r in recs if named(r)]
    kind = tv.asked_kind(text)
    if not hits and kind:
        by, hits = "kind", [r for r in recs if kind <= r.keys()]
    hits.sort(key=lambda r: ("site" not in r, "point" in r, _fold(r.get("dis") or ""), r["id"].id))
    none = None
    if not hits:
        sites = [str(r.get("dis") or r["id"].id) for r in recs if "site" in r]
        where = sites[0] if len(sites) == 1 else f"any of your {len(sites)} sites" if sites else "any site you can see"
        points = sum("point" in r for r in recs)
        rooms = any("space" in r or "room" in r for r in recs)
        kinds = "sites, equipment, rooms and points" if rooms else "sites, equipment and points"
        none = (f'Nothing on {where} has "{text}" in its name' + (f", or is tagged as that ({tv.plain(kind)})" if kind else "")
                + f". Searched {len(recs)} record{'' if len(recs) == 1 else 's'} ({kinds}), {points} of them points.")
    rows = app.backend.read_ids([oh.Ref(r["id"].id) for r in hits[:SEARCH_MAX]], sc)
    return {"rows": [json.loads(r.hayson()) for r in rows if r is not None], "more": len(hits) > SEARCH_MAX,
            "by": by, "none": none}


# ------------------------------------------------------------ templates

def _builtin_templates() -> list[dict]:
    from baler.single import demo, demo_sites

    def spec(name, markers, points):
        return {"id": f"builtin:{_slug(name)}", "name": name, "builtin": True,
                "equip": {m: True for m in markers.split()},
                "points": [{"key": k, "dis": d, "kind": kind, "unit": unit, "his": True,
                            "tags": {m: True for m in mk.split()}} for k, d, kind, unit, mk in points]}
    return [spec("Air handler", "ahu airHandlingEquip", demo.AHU),
            spec("Rooftop unit", "rtu", demo_sites.RTU),
            spec("VAV box with reheat", "vav terminalUnit airTerminalUnit", demo.VAV),
            spec("Chiller", "chiller", demo.CHILLER),
            spec("Chilled water pump", "pump chilled water", demo.PUMP),
            spec("Boiler", "boiler hot water", demo.BOILER),
            spec("Electric meter", "meter elec", demo.METER)]


def templates(app) -> list[dict]:
    with app.pool.connection() as conn:
        rows = conn.execute("SELECT id, name, body FROM record_templates ORDER BY name").fetchall()
    # cleaned here as well as when saved: one saved before its own unit's values were left out is as safe to use
    saved = [{**_general(json.loads(b)), "id": i, "name": n, "builtin": False} for i, n, b in rows]
    return _builtin_templates() + saved


_KEEP = {"dis", "id", "equipRef", "siteRef", "navId", "curVal", "curStatus", "hisStart", "hisEnd", "mod",
         "writeVal", "brickClass", "brickHasPart", "brickFeeds", "airRef", "bid", "tz", "curErr"}
# what belongs to the one unit a template was saved from: where it is, and which controller it is on
_ONE_UNIT = re.compile(r"(?:geo|bacnet|modbus|windrow|obix|opcua|snmp|sql|haystack|knx|sedona|niagara|ax|n4|mqtt)[A-Z]\w*"
                       r"|(?i:serial(?:num(?:ber)?)?|(?:ip|mac)(?:addr(?:ess)?)?|slotpath|(?:station|host)name|host|uri|url"
                       r"|busaddress|mstpmac|networknumber|timezone|password"
                       r"|(?:device|controller)_?(?:id|ip|name|instance|addr(?:ess)?|uri))")


def _general(tpl: dict) -> dict:
    """A template without the values that belong to one unit: its site, time zone, controller address or identity."""
    def keep(tags):
        # a command-affecting tag stays, so using an old template that has one is still refused, not quietly cleaned
        return {k: v for k, v in (tags or {}).items()
                if command_affecting(k) or (k not in _KEEP and not _ONE_UNIT.fullmatch(k))}

    return {**tpl, "equip": keep(tpl.get("equip")),
            "points": [{**p, "tags": keep(p.get("tags"))} for p in tpl.get("points") or []]}


def _plain(v):
    """A tag value as the edit API takes it: true for a marker, a number, {val, unit}, or text."""
    import openhay as oh

    if v is oh.MARKER:
        return True
    if isinstance(v, oh.Number):
        return {"val": float(v.val), "unit": v.unit} if v.unit else float(v.val)
    if isinstance(v, bool):
        return None
    if isinstance(v, (int, float, str)):
        return v
    return None


def template_from_equip(app, equip_uri: str, name: str) -> dict:
    import openhay as oh

    eq = [r for r in app.backend.read_ids([oh.Ref(ha.uri_to_ref(equip_uri))]) if r]
    if not eq:
        raise LookupError("no such equip")
    rec = eq[0]
    # what the equipment is, not what commands it can take or where they go: those stay on the records
    # (command_affecting)
    tags = {k: _plain(v) for k, v in rec.items() if k not in _KEEP and k != "equip" and _plain(v) is not None
            and not command_affecting(k)}
    pts = app.backend.read_filter(f"point and equipRef=={_hq.ref(rec['id'].id)}", 10000)
    points = []
    for p in pts:
        ptags = {k: _plain(v) for k, v in p.items() if k not in _KEEP and k not in ("point", "his", "kind", "unit", "tz")
                 and _plain(v) is not None and not command_affecting(k)}
        points.append({"key": _slug(ha.ref_to_uri(p["id"].id).rsplit("/", 1)[-1].rsplit(".", 1)[-1]),
                       "dis": str(p.get("dis", "")).removeprefix(str(rec.get("dis", ""))).strip() or str(p.get("dis", "")),
                       "kind": p.get("kind") or "Number", "unit": p.get("unit"), "his": "his" in p, "tags": ptags})
    return _general({"name": name, "equip": tags, "points": points})


def stamp(app, tpl: dict, site_uri: str | None, key: str, dis: str, claims: dict) -> dict:
    """Create an equip from a template, and its points (in the site's time zone). A template carrying a command
    marker (one saved before they were left out) is refused (ValueError): it would make points commandable."""
    marks = command_tags(tpl.get("equip") or {}) + sorted({t for p in tpl.get("points") or []
                                                           for t in command_tags(p.get("tags") or {})})
    if marks:
        raise ValueError(command_refusal(", ".join(dict.fromkeys(marks)), f"template {tpl.get('name')!r}: ")
                         + ", not from a template; nothing was made")
    tz = ha.DEFAULT_TZ
    if site_uri:
        import openhay as oh

        site = [r for r in app.backend.read_ids([oh.Ref(ha.uri_to_ref(site_uri))]) if r]
        tz = str(site[0].get("tz") or tz) if site else tz
    euri = record_edit.new_uri("equip", key)
    made = []
    with lock(app):
        if record_edit.exists(app.store, euri):
            raise FileExistsError("a record with that key already exists")
        record_edit.create_record(app.store, "equip", euri, {"dis": dis, "tags": tpl.get("equip") or {}}, site_uri)
        for p in tpl.get("points") or []:
            puri = record_edit.new_uri("point", f"{key}/{_slug(p['key'])}")
            # `his` is not set here: a point gets it from its first stored sample
            tags = {**(p.get("tags") or {}), "kind": p.get("kind") or "Number", "tz": tz}
            if p.get("unit"):
                tags["unit"] = p["unit"]
            record_edit.create_record(app.store, "point", puri, {"dis": f"{dis} {p['dis']}", "tags": tags}, euri)
            made.append(puri)
    _log(app, euri, "create", claims, {"template": tpl.get("name"), "points": len(made)})
    return {"id": euri, "points": made}


def register(app) -> None:
    from baler.single import access
    from baler.single.app import json_body, require, send_json

    def outside(claims, uri) -> bool:
        """A record the caller's sites don't hold: said as a missing one is."""
        return uri is not None and not access.scope(app, claims).allows(uri)

    @app.route("POST", "/records")
    def create(h, app, path, query, body):
        claims = require(h, app, "operator")
        if not claims:
            return
        req = json_body(h)
        kind = req.get("kind")
        sc = access.scope(app, claims)
        if access.limited(sc) and kind not in ("equip", "point"):  # a site, or a record under no site
            send_json(h, 403, {"error": "an account limited to some sites adds equipment and points to them"})
            return
        key = req.get("key") or (f"hand/{_slug(req.get('dis', ''))}" if kind == "site" else None)
        uri = record_edit.new_uri(kind, key)
        if record_edit.exists(app.store, uri):
            send_json(h, 409, {"error": "a record with that key already exists"})
            return
        link = None if kind == "site" else _uri(req.get("equip") if kind == "point" else req.get("parent") or req.get("site"))
        if (link is None and access.limited(sc)) or (link is not None and (
                not record_edit.exists(app.store, link) or not sc.allows(link))):
            send_json(h, 404, {"error": f"no such {'equip' if kind == 'point' else 'parent'}"})
            return
        marks = _command_guard(h, claims, req.get("tags"))
        if marks is None:
            return
        try:
            with lock(app), write_guard.editor():  # the one path for what a command depends on
                created = record_edit.create_record(app.store, kind, uri, req, link)
        except TypeError as exc:
            raise ValueError(str(exc)) from exc
        _log(app, uri, "create", claims, {k: v for k, v in req.items() if k != "key"})
        if marks:
            _command_audit(h, app, claims, uri, {t: req["tags"][t] for t in marks})
        send_json(h, 201, created)

    @app.route("PATCH", "/records")
    def patch(h, app, path, query, body):
        claims = require(h, app, "operator")
        if not claims:
            return
        req = json_body(h)
        uri = _uri(req.get("id"))
        if uri is None or not record_edit.exists(app.store, uri) or outside(claims, uri):
            send_json(h, 404, {"error": "no such record"})
            return
        marks = _command_guard(h, claims, req.get("set"), req.get("remove"))
        if marks is None:
            return
        before = {}
        if marks:
            import openhay as oh

            rec = next(iter(r for r in app.backend.read_ids([oh.Ref(ha.uri_to_ref(uri))]) if r), None) or {}
            before = {t: _plain(rec[t]) if t in rec else None for t in marks}
        try:
            with lock(app), write_guard.editor():  # the one path for what a command depends on
                changed = record_edit.apply_edit(app.store, uri, {**req, "id": uri})
        except TypeError as exc:
            raise ValueError(str(exc)) from exc
        _log(app, uri, "edit", claims, changed)
        if marks:
            _command_audit(h, app, claims, uri, {t: (req.get("set") or {}).get(t) for t in marks}, before)
        send_json(h, 200, {"id": uri, "changed": changed})

    @app.route("DELETE", "/records")
    def delete(h, app, path, query, body):
        # deleting a site, equip or point (and, with cascade, everything under it) is configuration: admin only.
        # Operators create and edit records (tagging); removing them was once theirs too (acceptance run 2,
        # orchestrator ruling 2026-12-23)
        claims = require(h, app, "admin")
        if not claims:
            return
        uri = _uri((query.get("id") or [None])[0])
        if uri is None or not record_edit.exists(app.store, uri) or outside(claims, uri):
            send_json(h, 404, {"error": "no such record"})
            return
        kids = children(app, uri)
        if (query.get("dry") or [""])[0] in ("1", "true"):
            send_json(h, 200, {"id": uri, "children": len(kids)})
            return
        if kids and (query.get("cascade") or [""])[0] not in ("1", "true"):
            send_json(h, 409, {"error": f"it has {len(kids)} records under it: delete with cascade=1 to remove them too",
                               "children": len(kids)})
            return
        gone = [*kids, uri]
        with lock(app), write_guard.editor():  # a record's limits go with it: an admin's delete, here (write_guard)
            for u in gone:
                record_edit.delete_record(app.store, u)
            forget(app, gone)
        for u in kids:
            _log(app, u, "delete", claims, {"with": uri})
        _log(app, uri, "delete", claims, {"children": len(kids)} if kids else {})
        send_json(h, 200, {"deleted": uri, "children": len(kids)})

    @app.route("POST", "/records/bulk")
    def bulk(h, app, path, query, body):
        """{filter | ids, set?, remove?, brickClass?, dry_run?}: one edit on every match."""
        claims = require(h, app, "operator")
        if not claims:
            return
        req = json_body(h)
        if req.get("ids"):
            ids = req["ids"] if isinstance(req["ids"], list) else None
            if ids is None or len(ids) > BULK_MAX:
                send_json(h, 400, {"error": f"ids is a list of record ids, at most {BULK_MAX}"})
                return
            # every id is a record that exists, or nothing is done (QA4 security: an id that named no record made
            # one; a malformed id was dropped and the others changed)
            uris = []
            for i in ids:
                u = _uri(i)
                if u is None:
                    send_json(h, 400, {"error": f"not a record id: {str(i)[:80]!r}; nothing was changed"})
                    return
                if not record_edit.exists(app.store, u) or outside(claims, u):
                    send_json(h, 404, {"error": f"no such record: {str(i)[:80]!r}; nothing was changed"})
                    return
                if u not in uris:
                    uris.append(u)
        elif isinstance(req.get("filter"), str) and req["filter"].strip():
            try:
                recs = app.backend.read_filter(req["filter"], BULK_MAX + 1, access.scope(app, claims))
            except Exception as exc:  # noqa: BLE001 - the filter's own error, as a 400 (a quote in it was a 500)
                send_json(h, 400, {"error": f"filter: {type(exc).__name__}: {str(exc)[:200]}"})
                return
            uris = [ha.ref_to_uri("@" + r["id"].id) for r in recs]
        else:
            send_json(h, 400, {"error": "send filter (a Haystack filter) or ids"})
            return
        if len(uris) > BULK_MAX:
            send_json(h, 400, {"error": f"more than {BULK_MAX} matches: narrow the filter"})
            return
        edit = {k: req[k] for k in ("set", "remove", "brickClass") if req.get(k)}
        if not edit:
            send_json(h, 400, {"error": "nothing to change: send set, remove and/or brickClass"})
            return
        if not isinstance(edit.get("set", {}), dict):  # {tag: value} only: pairs would pass unread
            send_json(h, 400, {"error": "set is {tag: value}; nothing was changed"})
            return
        if not isinstance(edit.get("remove", []), list):
            send_json(h, 400, {"error": "remove is [tag, ...]; nothing was changed"})
            return
        from baler.single import clinical

        bad = clinical.check_value(edit.get("set"))  # #408: as PATCH /records: a room type, or no tag
        if bad:
            send_json(h, 400, {"error": bad + "; nothing was changed"})
            return
        marks, gone = command_tags(edit.get("set", {})), command_removals(edit.get("remove", []))
        if marks or gone:  # never many points at once, whoever asks (taking a marker or a route away is allowed)
            why = command_refusal(", ".join(marks)) if marks else command_refusal(", ".join(gone), removing=True)
            send_json(h, 400, {"error": f"{why}, not a bulk edit; nothing was changed"})
            return
        try:  # a dry run refuses what the edit would refuse (QA4: it said matched 3 to a 400)
            record_edit.check_edits([(u, {**edit, "id": u}) for u in uris])
        except (ValueError, TypeError) as exc:
            send_json(h, 400, {"error": f"{exc}; nothing was changed"})
            return
        if req.get("dry_run") or not uris:
            send_json(h, 200, {"matched": len(uris), "changed": 0, "dry_run": True})
            return
        t0 = time.perf_counter()
        # all or none: every record's edit is checked, then written as one update, its audit rows with it, under
        # the record lock once (per record, another writer could land between two records and a rollback undo it)
        with lock(app):
            done = record_edit.apply_edits(app.store, [(u, {**edit, "id": u}) for u in uris])
            for u, changed in zip(uris, done, strict=True):
                _log(app, u, "bulk", claims, changed)
        send_json(h, 200, {"matched": len(uris), "changed": len(uris), "seconds": round(time.perf_counter() - t0, 2)})

    @app.route("GET", "/records/edits")
    def edits(h, app, path, query, body):
        claims = require(h, app, "viewer")
        if not claims:
            return
        uri = _uri((query.get("id") or [None])[0])
        if uri is None:
            send_json(h, 400, {"error": "id is required"})
            return
        if outside(claims, uri):
            send_json(h, 200, [])  # as a record with no edits
            return
        with app.pool.connection() as conn:
            rows = conn.execute("SELECT ts, action, user_sub, detail FROM record_edits WHERE entity_uri = ? "
                                "ORDER BY ts DESC LIMIT 100", (uri,)).fetchall()
        import openhay as oh

        rec = (app.backend.read_ids([oh.Ref(ha.uri_to_ref(uri))]) or [None])[0] if rows else None
        tz = ranges.record_zone(app, rec) if rows else None
        out = []
        for ts, action, sub, detail in rows:
            d = json.loads(detail or "{}")
            by = d.pop("by", sub)
            if by == sub and sub:  # an old row with only the subject: a key reads by its name
                try:
                    by = app.accounts.api_key_label(sub) or by
                except Exception:  # noqa: BLE001, S110 - the name is a nicety
                    pass
            # who made each change: not to a viewer (as /tagging/changes and /tagging/export)
            out.append({"ts": ts, "action": action, "detail": d, "tz": tz,
                        **({} if claims.get("role") == "viewer" else {"by": by})})
        send_json(h, 200, out)

    @app.route("GET", "/records/search")
    def find(h, app, path, query, body):
        claims = require(h, app, "viewer")
        if not claims:
            return
        text = " ".join((query.get("q") or [""])[0].split())
        if not text or len(text) > 200:
            send_json(h, 400, {"error": "q is the words to look for, up to 200 characters"})
            return
        send_json(h, 200, search(app, text, access.scope(app, claims)))

    @app.route("GET", "/records/units")
    def unit_names(h, app, path, query, body):
        """`area:20000 ft²` typed with a space is one value: the names that make it so. A name that is a Haystack
        tag as well (meter) stays a tag."""
        from baler.single import tagvocab, units

        if require(h, app, "viewer"):
            names = {*units._db()[0], *units.ALIASES}
            send_json(h, 200, sorted(n for n in names if not re.search(r"\s", n) and not tagvocab.is_haystack_tag(n)))

    @app.route("GET", "/records/templates")
    def list_templates(h, app, path, query, body):
        if not require(h, app, "viewer"):
            return
        send_json(h, 200, templates(app))

    @app.route("POST", "/records/templates")
    def save_template(h, app, path, query, body):
        claims = require(h, app, "operator")
        if not claims:
            return
        req = json_body(h)
        uri, name = _uri(req.get("from")), str(req.get("name") or "").strip()
        if uri is None or not name:
            send_json(h, 400, {"error": "send from (an equip id) and name"})
            return
        if outside(claims, uri):
            send_json(h, 404, {"error": "no such equip"})
            return
        try:
            tpl = template_from_equip(app, uri, name)
        except LookupError as exc:
            send_json(h, 404, {"error": str(exc)})
            return
        tid = uuid.uuid4().hex[:12]
        with app.pool.connection() as conn:
            if conn.execute("SELECT 1 FROM record_templates WHERE name = ?", (name,)).fetchone():
                send_json(h, 409, {"error": "a template with that name exists"})
                return
            conn.execute("INSERT INTO record_templates (id, name, body, created, created_by) VALUES (?, ?, ?, ?, ?)",
                         (tid, name, json.dumps(tpl), time.time(), _who(app, claims)))
        send_json(h, 201, {**tpl, "id": tid})

    @app.route("DELETE", "/records/templates/", "/records/templates/{id}")
    def delete_template(h, app, path, query, body):
        if not require(h, app, "operator"):
            return
        tid = path.rsplit("/", 1)[-1]
        with app.pool.connection() as conn:
            n = conn.execute("DELETE FROM record_templates WHERE id = ?", (tid,)).rowcount
        send_json(h, 200 if n else 404, {"deleted": tid} if n else {"error": "no such template (built-ins stay)"})

    @app.route("POST", "/records/from-template")
    def from_template(h, app, path, query, body):
        claims = require(h, app, "operator")
        if not claims:
            return
        req = json_body(h)
        tpl = next((t for t in templates(app) if t["id"] == req.get("template")), None)
        if tpl is None:
            send_json(h, 404, {"error": "no such template"})
            return
        dis = str(req.get("dis") or "").strip()
        if not dis:
            send_json(h, 400, {"error": "dis (the equip's name) is required"})
            return
        site = _uri(req.get("site")) if req.get("site") else None
        if (site is None and access.limited(access.scope(app, claims))) or outside(claims, site) or (
                site is not None and not record_edit.exists(app.store, site)):
            send_json(h, 404, {"error": "no such site"})
            return
        key = req.get("key") or "/".join(_slug(x) for x in re.split(r"[/:]", (site or "urn:x:hand").split(":", 2)[-1])
                                         if x) + f"/{_slug(dis)}"
        try:
            made = stamp(app, tpl, site, key, dis, claims)
        except FileExistsError as exc:
            send_json(h, 409, {"error": str(exc)})
            return
        send_json(h, 201, made)
