"""Set up a site by copying one like it (#573).

    POST /records/copy-site   {from, dis, tz, country?, area?, dry_run?}: the same units and points, with their tags,
                              under a new site. dry_run says what would be made, and makes nothing

Copied: every unit with its place under other units, its points, what feeds what (airRef and the like, pointing at the
copies), and the calendar; for an admin the tariff and the baseline limits too, which only an admin sets. Rules and
calculations need no copying: they apply wherever their filter matches.

Never copied: readings, computed points (their calculation makes them again), where and what one unit is (floor, room,
make, model, serial number), the location, time zone and floor area, controller addresses and connections, passwords,
whatever a command depends on (edit.command_affecting: an admin makes a point commandable, one at a time), contacts,
inspections, and who may see the site: the new one is given to nobody by this. The tag rules are the equipment
templates' own (edit._general)."""

from __future__ import annotations

import re

from baler import haystack_api as ha
from baler import hisquery as _hq
from baler import record_edit

MOST = 50_000  # records in one copy
# a site's own, beyond what a template already leaves out: said again for the new one, or not at all
_ONE_SITE = {"area", "shortName", "buildingNumber", "yearBuilt", "weatherSimulated"}
_STRUCTURE = {"site", "equip", "point", "his", "cur", "kind", "unit"}
_NOT_COPIED = ["readings", "location, floor area and time zone", "controller addresses and connections",
               "what makes a point commandable, and its write limits", "each unit's floor, room, make, model and serial number",
               "contacts and inspections", "days confirmed open, and the energy budget", "who may see the site", "settings made for the old site alone in a rule or calculation"]


_SECRET = re.compile(r"(?i)passw|secret|token|credential|username|api_?key")


class _Collect:
    """What record_edit.create_record writes, kept, so the whole site goes to the store in one write or not at all."""

    def __init__(self):
        self.triples = []

    def add_many(self, triples):
        self.triples += triples


def _tags(rec: dict) -> dict:
    """A record's tags as the copy may carry them."""
    from baler.single import edit, tagtable

    plain = {k: edit._plain(v) for k, v in rec.items()
             if k not in _STRUCTURE and not tagtable._not_value(k) and not edit.command_affecting(k) and not _SECRET.search(k)}
    return edit._general({"equip": {k: v for k, v in plain.items() if v is not None}})["equip"]


def _taken(used: set, key: str) -> str:
    """`key`, or key-2, key-3 when it is used already."""
    out, n = key, 1
    while out in used:
        n += 1
        out = f"{key}-{n}"
    used.add(out)
    return out


def plan(app, src: dict, dis: str, tz: str, tags: dict) -> dict:
    """What a copy of `src` makes: {uri, triples, equips: [name], points, no_command}. Reads only."""
    import openhay as oh

    from baler import ingest
    from baler.single import edit

    sid, old = src["id"].id, str(src.get("dis") or "")
    recs = app.backend.read_filter("siteRef==" + _hq.ref(sid), MOST + 1)
    if len(recs) > MOST:
        raise ValueError(f"that site has more than {MOST:,} records: too many to copy in one step")
    equips = {r["id"].id: r for r in recs if "equip" in r}
    points = [r for r in recs if "point" in r and not ha.is_computed(ha.ref_to_uri(r["id"].id)) and "calcId" not in r]

    def named(rec) -> str:  # "Alpha AHU-1" becomes "Beta AHU-1"
        name = str(rec.get("dis") or rec["id"].id)
        return name.replace(old, dis) if old else name

    uri = record_edit.new_uri("site", f"hand/{edit._slug(dis)}")
    if record_edit.exists(app.store, uri):
        raise FileExistsError("a site with that name was already made here")
    out, used, made = _Collect(), set(), {}
    record_edit.create_record(out, "site", uri, {"dis": dis, "tags": {
        **{k: v for k, v in _tags(src).items() if k not in _ONE_SITE}, **tags, "tz": tz}})
    for rid, rec in equips.items():
        made[rid] = record_edit.new_uri("equip", _taken(used, f"hand/{edit._slug(dis)}/{edit._slug(named(rec))}"))

    def make(kind, rec, new, parent):
        body = {"dis": named(rec), "tags": _tags(rec)}
        if rec.get("brickClass"):
            body["brickClass"] = str(rec["brickClass"])
        if kind == "point":
            body["tags"].update({"kind": str(rec.get("kind") or "Number"), "tz": tz}, **({"unit": str(rec["unit"])} if rec.get("unit") else {}))
        record_edit.create_record(out, kind, new, body, parent)
        for k, v in rec.items():  # what points at a unit of the old site points at its copy; any other ref is left out
            if isinstance(v, oh.Ref) and k.endswith("Ref") and k not in ("siteRef", "equipRef") and v.id in made:
                out.add_many([(record_edit.URIRef(new), p, o) for p, o in ingest._tag_triples(k, oh.Ref(made[v.id]))])

    for rid, rec in equips.items():
        parent = rec.get("equipRef")
        make("equip", rec, made[rid], made.get(getattr(parent, "id", None)) or uri)
    feeds = [(a, b) for a, r in equips.items() for b in _ids(r.get("brickFeeds")) if b in made]
    out.add_many([(record_edit.URIRef(made[a]), record_edit.BRICK.feeds, record_edit.URIRef(made[b])) for a, b in feeds])
    n = dropped = 0
    for p in points:
        eq = getattr(p.get("equipRef"), "id", None)
        if eq not in made:  # on no unit of the site: a point needs one
            continue
        name = named(p).removeprefix(named(equips[eq])).strip() or named(p)
        key = made[eq].removeprefix("urn:equip:")
        make("point", p, record_edit.new_uri("point", _taken(used, f"{key}/{edit._slug(name)}")), made[eq])
        n += 1
        dropped += bool(edit.command_tags(p))
    return {"uri": uri, "triples": out.triples, "equips": sorted(named(r) for r in equips.values()), "points": n,
            "left": len([r for r in recs if "point" in r]) - n, "no_command": dropped, "made": sorted(made.values())}


def _ids(v) -> list[str]:
    return [x.id for x in (v if isinstance(v, list) else [v]) if hasattr(x, "id")]


def register(app) -> None:
    from baler.single import access, edit, energy, site_calendar
    from baler.single.app import client_ip, json_body, require, send_json, text

    @app.route("POST", "/records/copy-site")
    def copy_site(h, app, path, query, body):
        import openhay as oh

        claims = require(h, app, "operator")
        if not claims:
            return
        if access.limited(access.scope(app, claims)):  # as POST /records: they add equipment to their sites, never a site
            send_json(h, 403, {"error": "an account limited to some sites adds equipment and points to them"})
            return
        req = json_body(h)
        uri, dis, tz = edit._uri(req.get("from")), text(req, "dis"), text(req, "tz")
        src = next((r for r in app.backend.read_ids([oh.Ref(ha.uri_to_ref(uri))]) if r), None) if uri else None
        if src is None or "site" not in src:
            send_json(h, 404, {"error": "no such site"})
            return
        if not dis or not tz:
            send_json(h, 400, {"error": "name the new site (dis) and give its own time zone (tz): neither is copied"})
            return
        if ha._zone(tz) is None:
            send_json(h, 400, {"error": f"no time zone is called {tz[:60]!r}: use one such as New_York or Europe/London"})
            return
        tags = {"geoCountry": text(req, "country")} if text(req, "country") else {}
        area = req.get("area")
        if area is not None:
            if not isinstance(area, dict) or set(area) != {"val", "unit"}:
                send_json(h, 400, {"error": "area is {val, unit}"})
                return
            tags["area"] = area
        admin, old = claims.get("role") == "admin", src["id"].id
        calendar = site_calendar.entries(app, old)
        with app.pool.connection() as conn:
            row = conn.execute("SELECT t.id, t.body FROM site_tariffs s JOIN tariffs t ON t.id = s.tariff_id "
                               "WHERE s.site_ref IN (?, ?)", (old, uri)).fetchone()
        limits = energy.limits_for(app, old)
        with edit.lock(app):
            try:
                p = plan(app, src, dis, tz, tags)
            except FileExistsError as exc:
                send_json(h, 409, {"error": str(exc)})
                return
            except TypeError as exc:
                raise ValueError(str(exc)) from exc
            says = {"site": dis, "tz": tz, "equips": p["equips"], "points": p["points"], "points_left_out": p["left"],
                    "points_not_commandable": p["no_command"], "calendar_entries": len(calendar),
                    "tariff": bool(row) and admin, "limits": bool(limits["own"]) and admin,
                    "admin_sets": [w for w, has in (("tariff", row), ("baseline limits", limits["own"])) if has and not admin],
                    "not_copied": _NOT_COPIED}
            if req.get("dry_run"):
                send_json(h, 200, {**says, "dry_run": True})
                return
            app.store.add_many(p["triples"])
        for u in [p["uri"], *p["made"]]:
            edit._log(app, u, "create", claims, {"copied_from": uri})
        new, who = ha.uri_to_ref(p["uri"]), edit._who(app, claims)
        if calendar:
            site_calendar.add(app, [{**{k: e[k] for k in ("from", "to", "kind", "label")}, "site": new} for e in calendar], who)
        if says["tariff"]:
            energy.assign(app, new, row[0])
        if says["limits"]:
            energy.set_limits(app, {"site": new, "cv_rmse_pct": limits["cv_rmse_pct"], "nmbe_pct": limits["nmbe_pct"],
                                    "source": limits["source"], "reason": f"copied from {src.get('dis') or old}"}, who)
        app.accounts.record(who, client_ip(h), "site copied", p["uri"], None, {
            "from": uri, "equipment": len(p["equips"]), "points": p["points"], "calendar entries": len(calendar)})
        send_json(h, 201, {**says, "id": p["uri"]})
