"""The tagging workbench over HTTP: the routes the Tagging page uses that need no guess. Changes go through
tagchanges; the model is read through tagbase. The suggestion engine's routes (/tagging/workbench,
/tagging/equip: baler.single.tagsuggest, experimental) are added when it is installed; without it,
everything here works on the model as it is tagged.

    GET  /tagging/sites                       progress per site (points tagged, on equipment, equips typed,
                                              rules runnable, conformance)
    GET  /tagging/point?id=                   one point: what its history says (and the engine's suggestion)
    GET  /tagging/picklist?q=&type=           point kinds in plain words, with the Brick class beside each
    GET  /tagging/templates                   per equipment kind, the points the rule packs need
    POST /tagging/pattern                     {site, match, markers, dry_run}: tag every point whose name or
                                              code matches a pattern (* and ?), previewed
    POST /tagging/like                        {from: equip id, to: [equip ids], dry_run}: make look-alikes
                                              look like a finished one (no `to`: the engine's look-alikes)
    POST /tagging/preview {ops}               what a change set would do
    POST /tagging/apply {ops, title, session} apply (operator); returns what was refreshed
    POST /tagging/undo {id}                   undo a change set
    GET  /tagging/changes                     the audit: change sets, newest first
    GET  /tagging/export?session=             a session as a file;  POST /tagging/reapply {doc, dry_run}
    GET  /tagging/validate?site=&naming=      problems ranked by damage: the rule each breaks, what to do, who
                                              can't see it, fixes; naming: a name pattern every point should match
    GET  /tagging/import-report               per source: what arrived, what's wrong, the fixes
    GET  /tagging/export-model?site=          the model for other Haystack tools (a .xeto file)
    GET  /tagging/equips?site=                the site's equips and their points, and points on no equip
    POST /tagging/equips-from-pattern         {site, pattern with a <capture>, type?, dry_run}: make the equips
                                              the capture finds and put the matching points on them; names
                                              that can't be equipment are refused, with the reason (refused)
    POST /tagging/move                        {site, match, equip | a <capture> naming it | "none" (off their
                                              equips: unassign), dry_run}
    GET/POST /tagging/saved-templates         per equip type, point patterns to tags, saved on the node
                                              ({name, type, rows: [{match, markers}]}; {name, delete: true})
    POST /tagging/template-apply              {site, name | template, dry_run}: to every equip of its type
    POST /tagging/refs-table                  {site, tag: ahuRef or any *Ref, text (the pasted or uploaded
                                              table: equip, parent) | rows, dry_run}: every ref in one change set
    GET  /tagging/csv?site=                   the site's equips and points as a CSV grid (tagtable: columns)
    POST /tagging/csv                         {site, csv: the edited file, dry_run}: its differences, one change
                                              set; unknown columns and bad values reported, not applied
    (tagops: every one of these is one change set, previewed, undoable and in the audit)
"""

from __future__ import annotations

import fnmatch
import re
import threading
from collections import defaultdict

from baler import haystack_api as ha
from baler import record_edit
from baler.single import tagbase, tagchanges, tagcheck, tagops, tagtable
from baler.single import tagvocab as tv

_CACHE: dict = {}
_LOCK = threading.Lock()


def _slug(text: str) -> str:
    return re.sub(r"[^A-Za-z0-9_.~-]+", "-", str(text)).strip("-").lower() or "x"


def state(app, site: str | None) -> tuple[dict, dict]:
    """Snapshot and identification for a site (the engine's, or the equipment as tagged: tagbase.identify),
    cached until the graph or history changes."""
    gen = (app.store.generation, site, id(tagbase.engine(app)))
    with _LOCK:
        hit = _CACHE.get(id(app))
        if hit and hit[0] == gen:
            return hit[1], hit[2]
    snap = tagbase.snapshot(app, site)
    ident = tagbase.identify(app, snap)
    with _LOCK:
        _CACHE[id(app)] = (gen, snap, ident)
    return snap, ident


def _drop_refused(h, claims: dict, ops) -> bool:
    """A drop op deletes an equip: admins only, like DELETE /records. Anyone else is refused the whole request
    (403, nothing applied); True when refused."""
    from baler.single.app import send_json

    if claims.get("role") == "admin" or not any(isinstance(o, dict) and o.get("op") == "drop" for o in ops or []):
        return False
    send_json(h, 403, {"error": "removing equipment is for an admin: ask one to drop it (nothing in this change was "
                                "applied; send it without the drop to apply the rest)"})
    return True


def _site_uri(snap: dict, g: dict, site: str | None) -> str | None:
    if g.get("site"):
        return ha.ref_to_uri("@" + g["site"])
    for s in snap["sites"].values():
        if g.get("src_site") and s["dis"] == g["src_site"]:
            return s["uri"]
    return ha.ref_to_uri("@" + site) if site else None


def equip_uri(snap: dict, g: dict, site: str | None) -> str:
    if g.get("existing"):
        return snap["equips"][g["existing"]]["uri"]
    s = _site_uri(snap, g, site) or "urn:site:x"
    return f"urn:equip:tag/{_slug(s.split(':', 2)[-1])}/{_slug(g.get('raw') or g['dis'])}"


def equip_ops(snap: dict, g: dict, etype: str, site: str | None, markers=None) -> list[dict]:
    """Make (or type) one equip and put its points on it. Its markers: the type's own and what the evidence in
    its name or points shows (tagbase.equip_markers), or exactly `markers` when given ("like" copies)."""
    uri = equip_uri(snap, g, site)
    markers = {m: True for m in (markers if markers is not None else tagbase.equip_markers(snap, g, etype))}
    if g.get("existing"):
        have = set(snap["equips"][g["existing"]]["markers"])
        ops = [{"op": "tags", "id": uri, "set": {k: v for k, v in markers.items() if k not in have}}] \
            if set(markers) - have else []
        st = None if snap["equips"][g["existing"]]["site"] else _site_uri(snap, g, site)
        return ops + ([{"op": "site", "id": uri, "site": st}] if st else [])
    ops = [{"op": "equip", "id": uri, "dis": g["dis"], "site": _site_uri(snap, g, site), "tags": markers}]
    ops += [{"op": "move", "id": snap["points"][i]["uri"], "equip": uri} for i in g["points"]]
    return ops


def point_ops(p: dict, markers) -> list[dict]:
    """A point's markers made `markers`. Its command markers (edit.command_affecting) are none of tagging's: one it
    has is never taken off here; one asked for is set, and the change set refuses it in plain words."""
    from baler.single import edit

    want = set(markers)
    have = {m for m in set(p["markers"]) - {"point", "his", "writable", "cur"} if not edit.command_affecting(m)}
    sets = {m: True for m in want - have}
    rm = sorted(m for m in have - want if m in tv.protos()["tags"] or m in tagcheck.H3_MAP or m == "supply")
    return [{"op": "tags", "id": p["uri"], "set": sets, "remove": rm}] if sets or rm else []


def progress(app) -> list[dict]:
    """Per site: how far tagging has come."""
    snap = tagbase.snapshot(app, None, with_stats=False)
    out = []
    for sid, s in snap["sites"].items():
        eqs = {k: e for k, e in snap["equips"].items() if e["site"] == sid}
        pts = [p for p in snap["points"].values() if (p["site"] == sid or p.get("src_site") == s["dis"])
               and "computed" not in p["markers"]]
        tagged = [p for p in pts if set(p["markers"]) & tv.FUNCTION]
        on_eq = [p for p in pts if p.get("equip") in eqs]
        typed = {k for k, e in eqs.items() if tagbase.existing_type(e["markers"])}
        run = poss = 0
        for k in typed:
            r = tagbase.runnable(tagbase.existing_type(eqs[k]["markers"]),
                                 [set(p["markers"]) for p in pts if p.get("equip") == k])
            run += len(r["runnable"])
            poss += r["possible"]
        out.append({"id": sid, "uri": s["uri"], "dis": s["dis"], "points": len(pts), "tagged": len(tagged),
                    "on_equip": len(on_eq), "equips": len(eqs), "equips_typed": len(typed), "rules_runnable": run,
                    "rules_possible": poss})
    return sorted(out, key=lambda x: x["dis"])


def pattern(app, site: str | None, match: str, markers: list[str]) -> list[dict]:
    """Ops tagging every point whose name, code or path matches `match` (* and ?, case-insensitive)."""
    snap, ident = state(app, site)
    owner = {pid: g for g in ident["equips"].values() for pid in g["points"]}
    m = match.lower()
    ops = []
    for pid, p in snap["points"].items():
        code = tagbase.point_code(p, owner[pid].get("raw")) if pid in owner else ""
        if any(fnmatch.fnmatchcase(x.lower(), m) for x in (p["name"], code, p.get("path") or "") if x):
            ops += point_ops(p, markers)
    return ops


def like(app, src_equip: str, targets: list[str] | None, site: str | None) -> list[dict]:
    """Make look-alikes look like a finished equip: each target point whose code matches one of the source's
    points gets the source point's tags; the target equip gets the source's kind. No targets: the engine's
    look-alikes and near misses (ValueError without the engine)."""
    snap, ident = state(app, site)
    groups = ident["equips"]
    src = next((g for g in groups.values() if g.get("existing") and snap["equips"][g["existing"]]["uri"] == src_equip),
               None)
    if src is None:
        raise LookupError("no such equip")
    from baler.single import edit

    # what the source's points are, not whether they can be commanded (edit.command_affecting: the record editor's)
    tpl = {tagbase.point_code(snap["points"][i], src.get("raw")):
           sorted(m for m in set(snap["points"][i]["markers"]) - {"point", "his", "writable", "cur"}
                  if not edit.command_affecting(m)) for i in src["points"]}
    et = tagbase.existing_type(snap["equips"][src["existing"]]["markers"])
    # the source's own kind markers, and nothing it doesn't have (a default per type is not the source)
    kind = sorted(set(snap["equips"][src["existing"]]["markers"]) & tagbase.EQUIP_KIND_MARKERS)
    if targets is None:
        eng = tagbase.engine(app)
        if eng is None:
            raise ValueError("say which equipment (to): finding look-alikes is the suggestion engine's")
        fams = eng.lookalikes(groups)
        fam = next((f for f in fams if src["key"] in f["members"]), None)
        keys = [k for k in (fam["members"] if fam else []) if k != src["key"]]
        keys += [n["key"] for n in (fam["near"] if fam else [])]
    else:
        keys = [g["key"] for g in groups.values() if equip_uri(snap, g, site) in set(targets)]
    ops = []
    for k in keys:
        g = groups[k]
        if et:
            # what the source carries, unless the target's own name or points say otherwise (then only what the
            # source is: like adds nothing the source lacks, and nothing the target's name contradicts)
            own = tv.equip_evidence(et, g.get("raw") or g.get("dis"),
                                    [snap["points"][i]["name"] for i in g["points"] if i in snap["points"]])
            medium = set(kind) - set(tv.EQUIP_MARKERS[et].split())
            ops += equip_ops(snap, g, et, site,
                             markers=kind if not own or set(own) == medium else sorted(set(kind) - medium))
        for i in g["points"]:
            code = tagbase.point_code(snap["points"][i], g.get("raw"))
            if tpl.get(code):
                ops += point_ops(snap["points"][i], tpl[code])
    return ops


def pack_templates() -> list[dict]:
    """Per equipment kind, the points its pack rules read, in plain words (derived, not hand-written)."""
    out = []
    for t, rules in sorted(tagbase.pack_needs().items()):
        need: dict[str, list] = defaultdict(list)
        for r in rules:
            for f in [r["point"], *r["sibs"]]:
                need[f].append(r["name"])
        pts = []
        for f, names in need.items():
            entry = next((e for e in tv.picklist() if tagbase.matches(set(e["markers"]), f) and e["pack"]), None)
            pts.append({"filter": f, "markers": entry["markers"] if entry else None,
                        "words": entry["words"] if entry else f, "brick": entry["brick"] if entry else None,
                        "rules": sorted(set(names))})
        out.append({"type": t, "name": tv.EQUIP_WORDS_PLAIN.get(t, t), "equip": tv.EQUIP_MARKERS.get(t, t).split(),
                    "points": sorted(pts, key=lambda x: -len(x["rules"]))})
    return out


# ------------------------------------------------------------------ a site-limited caller (baler.single.access)

def limited_state(app, site: str, sc) -> tuple[dict, dict]:
    """state() for one of a limited caller's sites, its sites list cut to theirs: a model export or a check's
    suggestion can't name another site."""
    snap, ident = state(app, site)
    return {**snap, "sites": {k: s for k, s in snap["sites"].items() if sc.allows_site(s["uri"])}}, ident


def reach(app, sc) -> set[str]:
    """What a limited caller's tagging may touch: what their sites hold in the graph, and the raw points and
    equips tagging counts as theirs before they are placed (tagbase.snapshot's site view: a source's site name)."""
    out = set(sc.members)
    for ref in sc.site_refs:
        snap = tagbase.snapshot(app, ref, with_stats=False)
        out |= {x["uri"] for x in snap["points"].values()} | {x["uri"] for x in snap["equips"].values()}
    return out


def ops_within(app, sc, ops) -> bool:
    """Every operation's records (its id, the equip it moves a point to, the site it puts a record on) are the
    limited caller's; a new equip may be made, on one of their sites."""
    if not isinstance(ops, list):
        return True  # the change code refuses a malformed list in its own words
    have = reach(app, sc)
    made = set()
    for op in ops:
        if not isinstance(op, dict):
            continue
        rid = str(op.get("id") or "")
        if op.get("op") == "equip" and not record_edit.exists(app.store, rid):
            made.add(rid)  # a new equip: on one of their sites (checked below)
            if not op.get("site") or not sc.allows_site(op["site"]):
                return False
            continue
        if rid not in have and rid not in made:
            return False
        if op.get("equip") not in (None, "", "none") and op["equip"] not in have and op["equip"] not in made:
            return False
        if op.get("site") and not sc.allows_site(op["site"]):
            return False
    return True


# ------------------------------------------------------------------ routes

def register(app) -> None:
    from baler.single.app import json_body, require, send_json
    from baler.single.edit import _who

    tagchanges.ensure(app)

    def q(query, k, default=None):
        return (query.get(k) or [default])[0]

    def site_id(query):
        s = q(query, "site")
        return s.lstrip("@") if s else None

    from baler.single import access

    def outside(h, claims, site) -> bool:
        """A site-limited caller works one of their sites at a time: no site, or another, is a 404 (sent)."""
        sc = access.scope(app, claims)
        if access.limited(sc) and (not site or not sc.allows_site(site)):
            send_json(h, 404, {"error": "no such site" if site else "choose one of your sites (site=)"})
            return True
        return False

    def snap_for(claims, site):
        sc = access.scope(app, claims)
        return limited_state(app, site, sc) if access.limited(sc) else state(app, site)

    @app.route("GET", "/tagging/sites")
    def sites(h, app, path, query, body):
        claims = require(h, app, "viewer")
        if claims:
            sc = access.scope(app, claims)
            send_json(h, 200, [r for r in progress(app) if not access.limited(sc) or sc.allows_site(r["uri"])])

    @app.route("GET", "/tagging/point")
    def one_point(h, app, path, query, body):
        claims = require(h, app, "viewer")
        if not claims or outside(h, claims, site_id(query)):
            return
        snap, ident = snap_for(claims, site_id(query))
        pid = (q(query, "id") or "").lstrip("@")
        p = snap["points"].get(pid)
        if p is None:
            send_json(h, 404, {"error": "no such point"})
            return
        s = ident["points"].get(pid)
        from baler import haystack_api as ha
        from baler.single import history

        with app.pool.connection() as conn:  # a calc output's readings shown here carry its marks, as everywhere
            marks = history.output_marks(conn, [ha.ref_to_uri(pid)]).get(ha.ref_to_uri(pid), {})
        send_json(h, 200, {"point": {**{k: v for k, v in p.items() if k != "tags"}, **marks}, "suggestion": s,
                           "show_at": ident.get("show_at"),
                           "data": tagbase.data_suggestions(p, tagbase.reading(ident, pid))})

    @app.route("GET", "/tagging/picklist")
    def picklist(h, app, path, query, body):
        if not require(h, app, "viewer"):
            return
        text, t = (q(query, "q") or "").lower(), q(query, "type")
        kind = tv.asked_kind(text)  # "supply fan command": the list calls it discharge (#410)
        out = [e for e in tv.picklist() if (not text or (kind and kind <= set(e["markers"]))
                                            or all(w in (e["words"].lower() + " " + " ".join(e["markers"]))
                                                   for w in set(text.split())))
               and (not t or t in e["equips"])]
        send_json(h, 200, [{k: e[k] for k in ("words", "markers", "brick", "kind", "equips", "pack", "doc")}
                           for e in out[:200]])

    @app.route("GET", "/tagging/templates")
    def templates(h, app, path, query, body):
        if require(h, app, "viewer"):
            send_json(h, 200, pack_templates())

    def _ops_or_preview(h, claims, req, ops, extra=None):
        extra = extra or {}
        sc = access.scope(app, claims)
        if access.limited(sc) and not ops_within(app, sc, ops):
            send_json(h, 404, {"error": "no such record"})
            return
        if not req.get("dry_run", True) and _drop_refused(h, claims, ops):
            return
        if req.get("dry_run", True):
            send_json(h, 200, {"ops": ops, **tagchanges.preview(app, ops), **extra})
            return
        if not ops:
            send_json(h, 200, {"ops": 0, "applied": 0, **extra})
            return
        try:
            res = tagchanges.apply(app, ops, _who(app, claims), str(req.get("title") or ""), req.get("session"))
        except (ValueError, TypeError, SyntaxError) as exc:
            send_json(h, 400, {"error": str(exc)})
            return
        send_json(h, 200, {"ops": len(ops), **res, **extra})

    def _site_of(req):
        return (str(req.get("site") or "")).lstrip("@") or None

    @app.route("GET", "/tagging/equips")
    def get_equips(h, app, path, query, body):
        claims = require(h, app, "viewer")
        if not claims or outside(h, claims, site_id(query)):
            return
        try:
            send_json(h, 200, tagops.site_equips(app, site_id(query)))
        except tagops.PatternError as exc:
            send_json(h, 400, {"error": str(exc)})

    @app.route("POST", "/tagging/equips-from-pattern")
    def post_equips_from_pattern(h, app, path, query, body):
        claims = require(h, app, "operator")
        if not claims:
            return
        req = json_body(h)
        if outside(h, claims, _site_of(req)):
            return
        try:
            ops, extra = tagops.equips_from_pattern(app, _site_of(req), req.get("pattern"), req.get("type") or None)
        except tagops.PatternError as exc:
            send_json(h, 400, {"error": str(exc)})
            return
        _ops_or_preview(h, claims, {**req, "title": req.get("title") or f"equipment from {req['pattern']}"}, ops, extra)

    @app.route("POST", "/tagging/move")
    def post_move(h, app, path, query, body):
        claims = require(h, app, "operator")
        if not claims:
            return
        req = json_body(h)
        if outside(h, claims, _site_of(req)):
            return
        eq = req.get("equip")
        try:
            ops, extra = tagops.move_by_pattern(app, _site_of(req), req.get("match"),
                                                eq if eq == "none" else ha.ref_to_uri(str(eq)) if eq else None)
        except tagops.PatternError as exc:
            send_json(h, 400, {"error": str(exc)})
            return
        _ops_or_preview(h, claims, {**req, "title": req.get("title") or f"move {req['match']}"}, ops, extra)

    @app.route("GET", "/tagging/saved-templates")
    def get_saved(h, app, path, query, body):
        if require(h, app, "viewer"):
            send_json(h, 200, tagops.templates(app))

    @app.route("POST", "/tagging/saved-templates")
    def post_saved(h, app, path, query, body):
        claims = require(h, app, "operator")
        if not claims:
            return
        req = json_body(h)
        try:
            if req.get("delete"):
                ok = tagops.delete_template(app, str(req.get("name") or ""))
                send_json(h, 200 if ok else 404, {"deleted": ok} if ok else {"error": "no such template"})
                return
            send_json(h, 200, tagops.save_template(app, req, _who(app, claims)))
        except tagops.PatternError as exc:
            send_json(h, 400, {"error": str(exc)})

    @app.route("POST", "/tagging/template-apply")
    def post_template_apply(h, app, path, query, body):
        claims = require(h, app, "operator")
        if not claims:
            return
        req = json_body(h)
        if outside(h, claims, _site_of(req)):
            return
        t = req.get("template")
        if t is None and req.get("name"):
            t = next((x for x in tagops.templates(app) if x["name"] == req["name"]), None)
            if t is None:
                send_json(h, 404, {"error": "no such template"})
                return
        try:
            ops, extra = tagops.apply_template(app, _site_of(req), t)
        except tagops.PatternError as exc:
            send_json(h, 400, {"error": str(exc)})
            return
        _ops_or_preview(h, claims, {**req, "title": req.get("title") or f"template {t.get('name')} on {t.get('type')}"},
                        ops, extra)

    @app.route("POST", "/tagging/refs-table")
    def post_refs_table(h, app, path, query, body):
        claims = require(h, app, "operator")
        if not claims:
            return
        req = json_body(h)
        if outside(h, claims, _site_of(req)):
            return
        try:
            ops, extra = tagtable.refs_from_table(app, _site_of(req), req.get("tag"), req.get("rows"), req.get("text"))
        except (tagops.PatternError, tagtable.TableError) as exc:
            send_json(h, 400, {"error": str(exc)})
            return
        _ops_or_preview(h, claims, {**req, "title": req.get("title") or f"{req['tag']} from a table"}, ops, extra)

    @app.route("GET", "/tagging/csv")
    def get_csv(h, app, path, query, body):
        claims = require(h, app, "viewer")
        if not claims or outside(h, claims, site_id(query)):
            return
        try:
            data = tagtable.export_csv(app, site_id(query)).encode()
        except tagops.PatternError as exc:
            send_json(h, 400, {"error": str(exc)})
            return
        h.send_response(200)
        h.send_header("Content-Type", "text/csv; charset=utf-8")
        h.send_header("Content-Disposition", 'attachment; filename="tagging-site.csv"')
        h.send_header("Content-Length", str(len(data)))
        h.end_headers()
        h.wfile.write(data)

    @app.route("POST", "/tagging/csv")
    def post_csv(h, app, path, query, body):
        claims = require(h, app, "operator")
        if not claims:
            return
        req = json_body(h)
        if outside(h, claims, _site_of(req)):
            return
        try:
            from baler.single import access

            ops, extra = tagtable.import_csv(app, _site_of(req), req.get("csv"), access.scope(app, claims))
        except (tagops.PatternError, tagtable.TableError) as exc:
            send_json(h, 400, {"error": str(exc)})
            return
        _ops_or_preview(h, claims, {**req, "title": req.get("title") or "from a CSV file"}, ops, extra)

    @app.route("POST", "/tagging/pattern")
    def post_pattern(h, app, path, query, body):
        claims = require(h, app, "operator")
        if not claims:
            return
        req = json_body(h)
        if not str(req.get("match") or "").strip() or not isinstance(req.get("markers"), list):
            send_json(h, 400, {"error": "send match (a name pattern, * and ?) and markers (a list of tags)"})
            return
        site = (req.get("site") or "").lstrip("@") or None
        if outside(h, claims, site):
            return
        _ops_or_preview(h, claims, {**req, "title": req.get("title") or f"pattern {req['match']}"},
                        pattern(app, site, req["match"], req["markers"]))

    @app.route("POST", "/tagging/like")
    def post_like(h, app, path, query, body):
        claims = require(h, app, "operator")
        if not claims:
            return
        req = json_body(h)
        if outside(h, claims, (req.get("site") or "").lstrip("@") or None):
            return
        sc = access.scope(app, claims)
        if access.limited(sc) and ha.ref_to_uri(str(req.get("from") or "")) not in reach(app, sc):
            send_json(h, 404, {"error": "no such equip"})
            return
        try:
            ops = like(app, ha.ref_to_uri(str(req.get("from") or "")), req.get("to"),
                       (req.get("site") or "").lstrip("@") or None)
        except LookupError as exc:
            send_json(h, 404, {"error": str(exc)})
            return
        except ValueError as exc:
            send_json(h, 400, {"error": str(exc)})
            return
        _ops_or_preview(h, claims, {**req, "title": req.get("title") or "make look-alikes like this one"}, ops)

    @app.route("POST", "/tagging/preview")
    def post_preview(h, app, path, query, body):
        claims = require(h, app, "viewer")
        if not claims:
            return
        ops = json_body(h).get("ops")
        if not isinstance(ops, list):
            send_json(h, 400, {"error": "send ops (a list of change operations)"})
            return
        sc = access.scope(app, claims)
        if access.limited(sc) and not ops_within(app, sc, ops):
            send_json(h, 404, {"error": "no such record"})
            return
        send_json(h, 200, tagchanges.preview(app, ops))

    @app.route("POST", "/tagging/apply")
    def post_apply(h, app, path, query, body):
        claims = require(h, app, "operator")
        if not claims:
            return
        req = json_body(h)
        if not isinstance(req.get("ops"), list) or not req["ops"]:
            send_json(h, 400, {"error": "send ops (a list of change operations)"})
            return
        if _drop_refused(h, claims, req["ops"]):
            return
        sc = access.scope(app, claims)
        if access.limited(sc) and not ops_within(app, sc, req["ops"]):
            send_json(h, 404, {"error": "no such record"})
            return
        source = None
        try:
            if req.get("suggestion") is not None:  # one of the engine's suggestions, accepted by this person
                if not getattr(app, "tag_source", None) or tagbase.engine(app) is None:
                    raise ValueError("suggestions are off on this node")
                source = app.tag_source(app, req["suggestion"], req["ops"])
            res = tagchanges.apply(app, req["ops"], _who(app, claims), str(req.get("title") or ""), req.get("session"),
                                   source=source)
            if source:
                app.tag_record(app, source["key"], source["outcome"], _who(app, claims), len(req["ops"]))
        except (ValueError, TypeError, SyntaxError) as exc:
            send_json(h, 400, {"error": str(exc)})
            return
        send_json(h, 200, res)

    @app.route("POST", "/tagging/undo")
    def post_undo(h, app, path, query, body):
        claims = require(h, app, "operator")
        if not claims:
            return
        try:
            send_json(h, 200, tagchanges.undo(app, str(json_body(h).get("id") or ""), _who(app, claims),
                                              may_delete=claims.get("role") == "admin"))
        except PermissionError as exc:
            send_json(h, 403, {"error": str(exc)})
        except LookupError as exc:
            send_json(h, 404, {"error": str(exc)})
        except tagchanges.Conflict as exc:
            send_json(h, 409, {"error": str(exc)})
        except (ValueError, TypeError, SyntaxError) as exc:
            send_json(h, 400, {"error": str(exc)})

    @app.route("GET", "/tagging/changes")
    def changes(h, app, path, query, body):
        claims = require(h, app, "viewer")
        if claims:
            out = tagchanges.history(app)
            if claims.get("role") not in ("admin", "operator"):  # who: operators and up, as export and /jobs
                out = [{k: v for k, v in c.items() if k not in ("who", "undone_by")} for c in out]
            send_json(h, 200, out)

    @app.route("GET", "/tagging/export")
    def export(h, app, path, query, body):
        claims = require(h, app, "viewer")
        if not claims:
            return
        doc = tagchanges.export(app, q(query, "session"))
        if claims.get("role") not in ("admin", "operator"):  # who made each change: operators and up, as /jobs
            doc["changes"] = [{k: v for k, v in c.items() if k != "who"} for c in doc["changes"]]
        send_json(h, 200, doc, {"Content-Disposition": 'attachment; filename="tagging-session.json"'})

    @app.route("POST", "/tagging/reapply")
    def reapply(h, app, path, query, body):
        claims = require(h, app, "operator")
        if not claims:
            return
        req = json_body(h)
        doc = req.get("doc")
        ops = [o for ch in ((doc or {}).get("changes") or [] if isinstance(doc, dict) else [])
               if isinstance(ch, dict) and isinstance(ch.get("ops"), list) for o in ch["ops"]]
        if req.get("dry_run", True) is not True and _drop_refused(h, claims, ops):
            return
        try:
            send_json(h, 200, tagchanges.reapply(app, req.get("doc"), _who(app, claims), bool(req.get("dry_run", True))))
        except (ValueError, TypeError, SyntaxError) as exc:
            send_json(h, 400, {"error": str(exc)})

    @app.route("GET", "/tagging/validate")
    def validate(h, app, path, query, body):
        claims = require(h, app, "viewer")
        if not claims or outside(h, claims, site_id(query)):
            return
        snap, ident = snap_for(claims, site_id(query))
        try:
            send_json(h, 200, tagcheck.validate(app, snap, ident, naming=q(query, "naming")))
        except tagops.PatternError as exc:
            send_json(h, 400, {"error": str(exc)})

    @app.route("GET", "/tagging/import-report")
    def import_report(h, app, path, query, body):
        if not require(h, app, "viewer"):
            return
        snap, _ident = state(app, None)
        send_json(h, 200, tagcheck.import_report(app, snap))

    @app.route("GET", "/tagging/export-model")
    def export_model(h, app, path, query, body):
        claims = require(h, app, "viewer")
        if not claims or outside(h, claims, site_id(query)):
            return
        snap, _ident = snap_for(claims, site_id(query))
        data = tagcheck.export_xeto(snap).encode()
        h.send_response(200)
        h.send_header("Content-Type", "text/plain; charset=utf-8")
        h.send_header("Content-Disposition", 'attachment; filename="baler-model.xeto"')
        h.send_header("Content-Length", str(len(data)))
        h.end_headers()
        h.wfile.write(data)
