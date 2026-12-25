"""Hand edits to records over HTTP, as compose's ingest_api serves them
(Baler#19, #24), plus what the single node's editor needs on top:

    POST   /records                  create a site, equip or point
    PATCH  /records                  edit one (dis, brickClass, set, remove)
    DELETE /records?id=[&cascade=1]  remove one (dry=1: only count what is under it); an equip's points or a site's equips and points
                                     go too with cascade=1 (without it, 409 and the count)
    POST   /records/bulk             the same edit on every match of a filter (or a list of ids); dry_run counts
    GET    /records/edits?id=        a record's edit history, newest first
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
import uuid

from baler import haystack_api as ha
from baler import record_edit

BULK_MAX = 10000
_LOCKS = threading.Lock()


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


def children(app, uri: str) -> list[str]:
    """The records under `uri`: an equip's points, a site's equips and points."""
    ref = "@" + ha.uri_to_ref(uri)
    recs = app.backend.read_filter(f"equipRef=={ref} or siteRef=={ref}", BULK_MAX)
    return [u for u in (ha.ref_to_uri("@" + r["id"].id) for r in recs) if u != uri]


def forget(app, uris: list[str]) -> dict:
    """Drop what points at deleted records by id outside the graph: dashboard
    scopes, tariff and weather assignments, pull checkpoints; open alarms on
    them are cleared. The graph side (Ref tags, brickHasPart) goes with
    record_edit.delete_record. Returns the counts, for the log and the tests."""
    gone = set(uris)
    hit = {"dashboards": 0, "site_tariffs": 0, "weather_sites": 0, "checkpoints": 0, "alarms": 0}
    now = time.time()
    with app.pool.connection() as conn, conn.transaction():
        for did, scope in conn.execute("SELECT id, scope FROM dashboards").fetchall():
            sc = json.loads(scope or "{}")
            kept = {k: [x for x in (sc.get(k) or []) if ha.ref_to_uri(str(x)) not in gone] for k in ("sites", "equips")}
            if kept != {k: sc.get(k) or [] for k in ("sites", "equips")}:
                conn.execute("UPDATE dashboards SET scope = ? WHERE id = ?", (json.dumps(kept), did))
                hit["dashboards"] += 1
        for table, col in (("site_tariffs", "site_ref"), ("weather_sites", "site_uri")):
            for (v,) in conn.execute(f"SELECT {col} FROM {table}").fetchall():
                if ha.ref_to_uri(str(v)) in gone:
                    conn.execute(f"DELETE FROM {table} WHERE {col} = ?", (v,))
                    hit[table] += 1
        for u in gone:
            hit["checkpoints"] += conn.execute("DELETE FROM haystack_pull_checkpoint WHERE point_uri = ?", (u,)).rowcount
            hit["alarms"] += conn.execute("UPDATE alarms SET cleared_at = ? WHERE point_uri = ? AND cleared_at IS NULL",
                                          (now, u)).rowcount
    return hit


def _slug(text: str) -> str:
    return re.sub(r"[^a-z0-9]+", "-", str(text).lower()).strip("-") or "x"


# ------------------------------------------------------------ templates

def _builtin_templates() -> list[dict]:
    from baler.single import demo

    def spec(name, markers, points):
        return {"id": f"builtin:{_slug(name)}", "name": name, "builtin": True,
                "equip": {m: True for m in markers.split()},
                "points": [{"key": k, "dis": d, "kind": kind, "unit": unit, "his": True,
                            "tags": {m: True for m in mk.split()}} for k, d, kind, unit, mk in points]}
    return [spec("Air handler", "ahu airHandlingEquip", demo.AHU),
            spec("VAV box with reheat", "vav terminalUnit airTerminalUnit", demo.VAV),
            spec("Chiller", "chiller", demo.CHILLER),
            spec("Chilled water pump", "pump chilled water", demo.PUMP),
            spec("Boiler", "boiler hot water", demo.BOILER),
            spec("Electric meter", "meter elec", demo.METER)]


def templates(app) -> list[dict]:
    with app.pool.connection() as conn:
        rows = conn.execute("SELECT id, name, body FROM record_templates ORDER BY name").fetchall()
    saved = [{**json.loads(b), "id": i, "name": n, "builtin": False} for i, n, b in rows]
    return _builtin_templates() + saved


_KEEP = {"dis", "id", "equipRef", "siteRef", "navId", "curVal", "curStatus", "hisStart", "hisEnd", "mod",
         "writeVal", "brickClass", "brickHasPart", "brickFeeds", "airRef", "bid"}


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
    tags = {k: _plain(v) for k, v in rec.items() if k not in _KEEP and k != "equip" and _plain(v) is not None}
    pts = app.backend.read_filter(f"point and equipRef==@{rec['id'].id}", 10000)
    points = []
    for p in pts:
        ptags = {k: _plain(v) for k, v in p.items() if k not in _KEEP and k not in ("point", "his", "kind", "unit", "tz")
                 and _plain(v) is not None}
        points.append({"key": _slug(ha.ref_to_uri(p["id"].id).rsplit("/", 1)[-1].rsplit(".", 1)[-1]),
                       "dis": str(p.get("dis", "")).removeprefix(str(rec.get("dis", ""))).strip() or str(p.get("dis", "")),
                       "kind": p.get("kind") or "Number", "unit": p.get("unit"), "his": "his" in p, "tags": ptags})
    return {"name": name, "equip": tags, "points": points}


def stamp(app, tpl: dict, site_uri: str | None, key: str, dis: str, claims: dict) -> dict:
    """Create an equip from a template, and its points (in the site's time zone)."""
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
        try:
            with lock(app):
                created = record_edit.create_record(app.store, kind, uri, req, link)
        except TypeError as exc:
            raise ValueError(str(exc)) from exc
        _log(app, uri, "create", claims, {k: v for k, v in req.items() if k != "key"})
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
        try:
            with lock(app):
                changed = record_edit.apply_edit(app.store, uri, {**req, "id": uri})
        except TypeError as exc:
            raise ValueError(str(exc)) from exc
        _log(app, uri, "edit", claims, changed)
        send_json(h, 200, {"id": uri, "changed": changed})

    @app.route("DELETE", "/records")
    def delete(h, app, path, query, body):
        claims = require(h, app, "operator")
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
        with lock(app):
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
            out.append({"ts": ts, "action": action, "detail": d,
                        **({} if claims.get("role") == "viewer" else {"by": by})})
        send_json(h, 200, out)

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
