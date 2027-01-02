"""Points from a points list (#539): a CSV of the points a building will have, made into equipment and points before
any controller is connected, and matched to a controller's objects when one is.

    GET   /points/list              the points made from a list and whether each has been connected; ?site=, ?point=
    POST  /points/list              operator: {file, csv, site, dry_run?}: preview, or make them
    POST  /points/list/match        operator: {equip, objects: [{object_identifier, name, units}]}: which object is which point

Columns: equip, point, function (sensor, cmd, sp or synthetic), kind (Number, Bool or Str), unit (on a Number; "none"
where it has none), and where known object (analog-input,3 or AI3) and tags. What a point needs is Project Haystack's:
its site and equipment, one function, its kind, and a unit on a number.

A point is made under the very topic the BACnet driver will publish it on, so connecting it needs no merge: its readings
land on the record already there. It counts as connected once it holds a reading later than any history loaded onto it from a file."""

from __future__ import annotations

import csv
import io
import re
import time

from baler import haystack_api as ha
from baler import record_edit
from baler.single import units

SCHEMA = """CREATE TABLE IF NOT EXISTS planned_points (
    uri TEXT PRIMARY KEY, equip_uri TEXT NOT NULL, object TEXT, ts REAL NOT NULL, who TEXT, file TEXT NOT NULL)"""
FUNCTIONS = ("sensor", "cmd", "sp", "synthetic")
KINDS = {"number": "Number", "bool": "Bool", "boolean": "Bool", "str": "Str", "string": "Str"}
_TYPES = {"ai": "analog-input", "ao": "analog-output", "av": "analog-value", "bi": "binary-input", "bo": "binary-output",
          "bv": "binary-value", "mi": "multi-state-input", "mo": "multi-state-output", "mv": "multi-state-value",
          "msi": "multi-state-input", "mso": "multi-state-output", "msv": "multi-state-value"}
_NOT_TAGS = {"site", "equip", "point", "his", "cur", "id", "dis", "kind", "unit", "tz", *FUNCTIONS}
MAX_ROWS = 20_000


def object_id(text: str) -> str | None:
    """AI3, AI-3, analog-input:3 -> analog-input,3 as the driver writes it; None when it says none."""
    t = re.sub(r"\s+", "", text.lower())
    if not t:
        return None
    m = re.fullmatch(r"([a-z][a-z-]*?)[-,:]?(\d+)", t)
    kind = m and _TYPES.get(m[1], m[1])
    if not m or kind not in _TYPES.values():
        raise ValueError(f"{text!r} is not a BACnet object (like AI3 or analog-input,3)")
    return f"{kind},{m[2]}"


def _plain(name: str) -> str:
    return re.sub(r"[\W_]+", "", name.casefold())


def read_list(app, text, site_uri: str, site_rec: dict) -> tuple[list[dict], list[dict]]:
    """(the points the list asks for, the rows refused with why). Makes nothing."""
    from baler.single import edit

    if not isinstance(text, str) or not text.strip():
        raise ValueError("send the list's text as csv")
    rows = list(csv.DictReader(io.StringIO(text.lstrip("\ufeff")), restval=""))
    head = {(k or "").strip().lower() for k in (rows[0] if rows else {})}
    missing = [c for c in ("equip", "point", "function", "kind") if c not in head]
    if missing:
        raise ValueError(f"the first row names the columns: {', '.join(missing)} missing (equip, point, function, kind, unit; object and tags where known)")
    if len(rows) > MAX_ROWS:
        raise ValueError(f"at most {MAX_ROWS:,} rows at once")
    route = app.windrow.settings()["site"]
    if not re.fullmatch(r"[A-Za-z0-9_.,~-]+", route):
        raise ValueError(f"the BACnet site id is {route!r}: give it letters, digits, - or _ in Connectors first, as points are named by it")
    out, refused, seen = [], [], {}
    for n, raw in enumerate(rows, 2):
        r = {(k or "").strip().lower(): (v or "").strip() if isinstance(v, str) else "" for k, v in raw.items()}
        if not any(r.values()):
            continue
        try:
            for col in ("equip", "point"):
                if not re.search(r"[a-z0-9]", r[col].lower()):
                    raise ValueError(f"{col} needs a name")
            fn = [f for f in re.split(r"[\s,;]+", r["function"].lower()) if f]
            if len(fn) != 1 or fn[0] not in FUNCTIONS:
                raise ValueError("function is exactly one of sensor, cmd, sp or synthetic")
            kind = KINDS.get(r["kind"].lower())
            if not kind:
                raise ValueError("kind is Number, Bool or Str")
            unit = r.get("unit", "")
            if kind == "Number" and not unit:
                raise ValueError("a Number needs its unit (write none where it has none)")
            unit = None if unit.lower() == "none" or kind != "Number" else units.unit(unit)
            if unit is None and kind == "Number" and r["unit"].lower() != "none":
                raise ValueError(f"no unit named {r['unit']!r}")
            tags = [t for t in re.split(r"[\s,;]+", r.get("tags", "")) if t]
            from baler.single import health_safety as hs

            marks_hs = [t for t in tags if t.lower() in hs.MARKERS]
            if marks_hs:  # #408: a point's mark protects nothing: the engine reads the unit's, or the site's
                raise ValueError(f"{', '.join(marks_hs)} on a point protects nothing: mark the unit it belongs to "
                                 "with the room it serves, where the unit's record is edited")
            # #628: a tag made from the graph (siteRef, curVal) is refused with its row, before any row is made
            wrong = [t for t in tags if t in _NOT_TAGS or t in record_edit.RESERVED_TAGS or not re.fullmatch(r"[a-z][A-Za-z0-9_]*", t)]
            if wrong:
                raise ValueError(f"tags are markers like discharge air temp, not {', '.join(wrong)}")
            marks = edit.command_tags(tags)
            if marks:
                raise ValueError(edit.command_refusal(", ".join(marks), "") + ", not from a file")
            obj = object_id(r.get("object", ""))
            key = f"fbf/{route}/{edit._slug(str(site_rec.get('dis') or site_uri))}-{edit._slug(r['equip'])}"
            uri = record_edit.new_uri("point", f"{key}/{edit._slug(r['point'])}")
            if uri in seen:
                raise ValueError(f"the same point as row {seen[uri]}")
            seen[uri] = n
            out.append({"row": n, "uri": uri, "equip_uri": record_edit.new_uri("equip", key), "equip": r["equip"], "dis": r["point"],
                        "object": obj, "exists": record_edit.exists(app.store, uri),
                        "tags": {**{t: True for t in tags}, fn[0]: True, "kind": kind, "tz": str(site_rec.get("tz") or ha.DEFAULT_TZ),
                                 **({"unit": unit.symbol} if unit else {})}})
        except (ValueError, KeyError) as exc:
            refused.append({"row": n, "name": f"{r.get('equip', '')} {r.get('point', '')}".strip(), "why": str(exc)})
    # equipment that is here already but isn't this list's own: its points would be made on a second record of it
    here = {str(e.get("dis") or "").casefold(): ha.ref_to_uri(e["id"].id) for e in app.backend.read_filter("equip", None)
            if getattr(e.get("siteRef"), "id", None) == ha.uri_to_ref(site_uri)}
    for p in [p for p in out if here.get(p["equip"].casefold(), p["equip_uri"]) != p["equip_uri"]]:
        out.remove(p)
        refused.append({"row": p["row"], "name": f"{p['equip']} {p['dis']}", "why": f"{p['equip']} is on this site already and wasn't made from a points list"})
    return out, sorted(refused, key=lambda x: x["row"])


def planned(app, scope, point: str | None = None) -> list[dict]:
    """The points made from a list that `scope` reaches and that are still here: each with its record and whether it holds
    a reading that didn't come from a history file."""
    import openhay as oh

    with app.pool.connection() as conn:
        rows = conn.execute("SELECT l.uri, l.equip_uri, l.object, l.ts, l.who, l.file, p.last_ts > COALESCE("
                            "(SELECT ROUND(MAX(h.to_ts) * 1000) FROM history_loads h WHERE h.point_uri = l.uri), 0) FROM planned_points l "
                            "LEFT JOIN points p ON p.uri = l.uri WHERE l.uri = COALESCE(?, l.uri) ORDER BY l.uri", (point,)).fetchall()
    rows = [r for r in rows if scope.allows(r[0])]
    if not rows:
        return []
    recs = app.backend.read_ids([oh.Ref(ha.uri_to_ref(r[0])) for r in rows])
    eq = sorted({r[1] for r in rows})
    equips = dict(zip(eq, app.backend.read_ids([oh.Ref(ha.uri_to_ref(u)) for u in eq])))
    return [{"uri": r[0], "equip_uri": r[1], "object": r[2], "ts": r[3], "who": r[4], "file": r[5], "connected": bool(r[6]),
             "rec": rec, "equip": str((equips.get(r[1]) or {}).get("dis") or ""),
             "site": getattr(rec.get("siteRef"), "id", None)} for r, rec in zip(rows, recs) if rec]


def match(points: list[dict], objects: list) -> list[dict]:
    """Each point of an equipment with the controller's object that is it: by the object the list gives, else by name. A
    point whose kind or unit isn't the object's is said, not matched: its readings would carry the wrong unit."""
    from baler.single import tagvocab

    objs = [o for o in objects if isinstance(o, dict) and isinstance(o.get("object_identifier"), str)]
    by_id = {o["object_identifier"]: o for o in objs}
    by_name: dict[str, list] = {}
    for o in objs:
        by_name.setdefault(_plain(str(o.get("name") or "")), []).append(o)
    out = []
    for p in points:
        named = by_name.get(_plain(str(p["rec"].get("dis") or "")), [])
        o = by_id.get(p["object"]) if p["object"] else named[0] if len(named) == 1 else None
        kind, unit, why = p["rec"].get("kind"), p["rec"].get("unit"), None
        if o is None:
            why = f"the controller has no {p['object']}" if p["object"] else f"{len(named)} objects have this name" if named else "no object has this name"
        else:
            typed = "Number" if o["object_identifier"].startswith("analog") else "Bool" if o["object_identifier"].startswith("binary") else kind
            theirs = tagvocab.unit_of(str(o.get("units") or ""))
            if typed != kind:
                why = f"the list says {kind}, the controller's object is {typed}"
            elif theirs and unit and units.name(theirs) != units.name(unit):
                why = f"the list says {unit}, the controller {theirs}: correct the point's unit first"
        out.append({"point": "@" + ha.uri_to_ref(p["uri"]), "label": p["uri"].rsplit("/", 1)[1], "dis": p["rec"].get("dis"), "unit": unit,
                    "object": o["object_identifier"] if o and not why else None, "why": why})
    return out


def register(app) -> None:
    import openhay as oh

    from baler.single import access, edit
    from baler.single.app import json_body, require, send_json

    with app.pool.connection() as conn:
        conn.execute(SCHEMA)

    @app.route("GET", "/points/list")
    def get_list(h, app, path, query, body):
        claims = require(h, app, "viewer")
        if not claims:
            return
        sc, arg = access.scope(app, claims), lambda k: (query.get(k) or [None])[0]
        site = ha.uri_to_ref(edit._uri(arg("site"))) if edit._uri(arg("site")) else None
        rows = [p for p in planned(app, sc, edit._uri(arg("point"))) if site in (None, p["site"])]
        send_json(h, 200, [{"id": "@" + ha.uri_to_ref(p["uri"]), "dis": p["rec"].get("dis"), "equip": p["equip"], "prefix": p["equip_uri"][len("urn:equip:"):],
                            "equip_id": "@" + ha.uri_to_ref(p["equip_uri"]), "site": p["site"], "object": p["object"], "connected": p["connected"],
                            "file": p["file"], "ts": p["ts"], "who": None if access.limited(sc) else p["who"]} for p in rows])

    @app.route("POST", "/points/list")
    def post_list(h, app, path, query, body):
        claims = require(h, app, "operator")
        if not claims:
            return
        req = json_body(h)
        site = edit._uri(req.get("site")) if isinstance(req, dict) else None
        rec = next(iter(app.backend.read_ids([oh.Ref(ha.uri_to_ref(site))])), None) if site and access.scope(app, claims).allows(site) else None
        if rec is None or "site" not in rec:
            send_json(h, 404, {"error": "no such site"})
            return
        try:
            name = str(req.get("file") or "").strip()[:200]
            if not name:
                raise ValueError("say which file this is (file): it is kept with the points")
            points, refused = read_list(app, req.get("csv"), site, rec)
        except (ValueError, csv.Error) as exc:
            send_json(h, 400, {"error": str(exc)})
            return
        made = 0
        if req.get("dry_run", True) is False:
            who = edit._who(app, claims)
            with edit.lock(app):  # as every record write takes; a command marker here is write_guard's to refuse, as from any file
                for p in points:
                    if record_edit.exists(app.store, p["uri"]):
                        continue
                    if not record_edit.exists(app.store, p["equip_uri"]):
                        record_edit.create_record(app.store, "equip", p["equip_uri"], {"dis": p["equip"]}, site)
                        edit._log(app, p["equip_uri"], "create", claims, {"dis": p["equip"], "file": name})
                    record_edit.create_record(app.store, "point", p["uri"], {"dis": p["dis"], "tags": p["tags"]}, p["equip_uri"])
                    edit._log(app, p["uri"], "create", claims, {"dis": p["dis"], "tags": p["tags"], "file": name})
                    with app.pool.connection() as conn:
                        conn.execute("INSERT OR REPLACE INTO planned_points (uri, equip_uri, object, ts, who, file) VALUES (?,?,?,?,?,?)",
                                     (p["uri"], p["equip_uri"], p["object"], time.time(), who, name))
                    made += 1
        send_json(h, 200, {"made": made, "not_imported": refused, "points": [
            {"row": p["row"], "equip": p["equip"], "dis": p["dis"], "object": p["object"], "exists": p["exists"],
             "tags": [k if v is True else f"{k}: {v}" for k, v in p["tags"].items()]} for p in points]})

    @app.route("POST", "/points/list/match")
    def post_match(h, app, path, query, body):
        claims = require(h, app, "operator")
        if not claims:
            return
        req = json_body(h)
        equip = edit._uri(req.get("equip")) if isinstance(req, dict) else None
        mine = [p for p in planned(app, access.scope(app, claims)) if p["equip_uri"] == equip and not p["connected"]]
        if not mine or not isinstance(req.get("objects"), list):
            send_json(h, 404 if not mine else 400, {"error": "no points of that equipment are waiting for a controller" if not mine else "objects is a list"})
            return
        send_json(h, 200, match(mine, req["objects"]))
