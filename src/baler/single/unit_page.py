"""What a unit's own page leads with (#400), where it is and what it is (#532).

    GET /records/summary?id=   an equip: its place, make, model and serial number, whether it runs, each reading beside
                               its setpoint, and the units that feed it with theirs. A site: its type, number and
                               address, and how many of its points have readings yet

Where and what a unit is are ordinary tags, written through the record editor (PATCH /records) like any other and in
the tagging file's values column: floor, room, make, model, serialNumber; a site's primaryFunction (its type, as
Haystack spells the ENERGY STAR property type), buildingNumber and geoAddr."""

from __future__ import annotations

from baler import haystack_api as ha
from baler import hisquery as _hq

PLACE = ("floor", "room", "make", "model", "serialNumber")  # an equip's, each text
SITE_FACTS = ("primaryFunction", "buildingNumber", "geoAddr", "geoCity")
# a setpoint may be narrower than what it is for: "zone air temp occ cooling sp" is a zone temperature's setpoint.
# Any other extra word (discharge, min, max) makes it another quantity's, or a limit
_MODES = {"effective", "occ", "unocc", "occupied", "unoccupied", "standby", "cool", "heat", "cooling", "heating"}
_ROLE = {"point", "his", "cur", "writable", "sensor", "sp", "cmd"}
_NOT_UPSTREAM = {"id", "siteRef", "equipRef", "spaceRef", "floorRef", "systemRef", "weatherStationRef"}


def words(v) -> str | None:
    """A text or number tag as a person reads it (room:203 typed as a tag is the number 203); None for any other."""
    import openhay as oh

    if isinstance(v, str):
        return v.strip() or None
    if isinstance(v, oh.Number):
        return f"{v.val:g}"
    return f"{v:g}" if isinstance(v, (int, float)) and not isinstance(v, bool) else None


def place_words(rec) -> str:
    """The room and floor a record is found by, beside its name (edit.search)."""
    out = [f"{t} {w}" for t in ("room", "floor") if (w := words(rec.get(t)))]
    return " ".join(out + [str(getattr(rec.get(t), "dis", None) or "") for t in ("spaceRef", "floorRef")])


def _dis(rec) -> str:
    return str(rec.get("dis") or rec["id"].id)


def _markers(rec) -> frozenset:
    import openhay as oh

    return frozenset(k for k, v in rec.items() if v is oh.MARKER) - _ROLE


def _reading(p: dict) -> dict:
    import openhay as oh

    v = p.get("curVal")
    num = isinstance(v, oh.Number)
    end = p.get("hisEnd")
    return {"id": p["id"].id, "dis": _dis(p), "val": v.val if num else v if isinstance(v, (bool, int, float, str)) else None,
            "unit": (v.unit if num else None) or p.get("unit"), "at": end.timestamp() if hasattr(end, "timestamp") else None,
            "status": p.get("curStatus"), "why": str(p["curErr"]) if p.get("curErr") else None}


def readings(app, equip_ref: str) -> list[dict]:
    """The unit's points now, those with a setpoint first (each beside it), then the rest by name."""
    pts = app.backend.read_filter("point and equipRef==" + _hq.ref(equip_ref), 1000)
    sps = [(_markers(p), p) for p in pts if "sp" in p]
    out = []
    for p in pts:
        if "sp" in p:
            continue
        mine = _markers(p)
        # "temp" alone would match every temperature setpoint on the unit: two words at least
        near = [s for m, s in sps if "sensor" in p and len(mine) > 1 and mine <= m and m - mine <= _MODES
                and s.get("unit") == p.get("unit")]
        out.append({**_reading(p), "setpoints": [_reading(s) for s in near], "zone": "zone" in p})
    used = {s["id"] for r in out for s in r["setpoints"]}
    out += [{**_reading(p), "setpoints": [], "zone": "zone" in p} for _m, p in sps if p["id"].id not in used]
    return sorted(out, key=lambda r: (not r["setpoints"], not r["zone"], r["dis"].lower()))


def running(app, equip_ref: str) -> dict | None:
    """Whether the unit says it runs: its run status point (a fan's before any other), or None when it has none."""
    pts = app.backend.read_filter("point and run and sensor and equipRef==" + _hq.ref(equip_ref), 50)
    pts = sorted((p for p in pts if p.get("kind") == "Bool"), key=lambda p: ("fan" not in p, _dis(p)))
    return _reading(pts[0]) if pts else None


def upstream(app, rec, sc) -> list[dict]:
    """The equipment that feeds this unit: what its refs name (airRef, ahuRef, chilledWaterRef...), and what the
    graph says feeds it. Only what the caller may see."""
    import openhay as oh

    refs = {v.id: k for k, v in rec.items() if isinstance(v, oh.Ref) and k.endswith("Ref") and k not in _NOT_UPSTREAM}
    for r in app.backend.read_filter("equip and brickFeeds==" + _hq.ref(rec["id"].id), 20):
        refs.setdefault(r["id"].id, "feeds")
    refs.pop(rec["id"].id, None)
    found = app.backend.read_ids([oh.Ref(i) for i in sorted(refs) if sc.allows(ha.ref_to_uri(i))][:10])
    return [{"id": r["id"].id, "dis": _dis(r), "tag": refs[r["id"].id], "running": running(app, r["id"].id),
             "readings": [x for x in readings(app, r["id"].id) if x["setpoints"]][:4]} for r in found if r and "equip" in r]


def summary(app, rec, sc) -> dict:
    from baler.single import ranges

    rid = rec["id"].id
    out = {"id": rid, "dis": _dis(rec), "tz": ranges.record_zone(app, rec)}
    if "site" in rec:
        pts = app.backend.read_filter("point and siteRef==" + _hq.ref(rid), None)
        return {**out, "kind": "site", "facts": {k: words(rec.get(k)) for k in SITE_FACTS}, "points": len(pts),
                "with_readings": sum("hisEnd" in p for p in pts)}
    site = next(iter(r for r in app.backend.read_ids([rec["siteRef"]]) if r), None) if rec.get("siteRef") else None
    place = {k: words(rec.get(k)) for k in PLACE}
    for tag, ref in (("room", "spaceRef"), ("floor", "floorRef")):
        place[tag] = place[tag] or getattr(rec.get(ref), "dis", None)
    return {**out, "kind": "equip", "site": {k: words(site.get(k)) for k in ("dis", "geoAddr", "geoCity")} if site else None,
            "place": place, "running": running(app, rid), "readings": readings(app, rid), "upstream": upstream(app, rec, sc)}


def register(app) -> None:
    from baler.single import access, edit
    from baler.single.app import require, send_json

    def record(h, query, kinds):
        """(claims, scope, record) of the caller's own, or None after an answer; one elsewhere reads as missing."""
        import openhay as oh

        claims = require(h, app)
        if not claims:
            return None
        sc = access.scope(app, claims)
        uri = edit._uri((query.get("id") or [None])[0])
        rec = next((r for r in app.backend.read_ids([oh.Ref(ha.uri_to_ref(uri))]) if r), None) if uri and sc.allows(uri) else None
        if rec is None or not any(k in rec for k in kinds):
            send_json(h, 404, {"error": "no such " + " or ".join(kinds)})
            return None
        return claims, sc, rec

    @app.route("GET", "/records/summary")
    def get_summary(h, app, path, query, body):
        got = record(h, query, ("equip", "site"))
        if got:
            send_json(h, 200, summary(app, got[2], got[1]))
