"""
Clinical rooms (#408): which room a unit serves, set where its record is edited, and what that changes.

    GET /records/clinical?id=   a unit: the room it serves, why it counts as clinical, and the rules withheld on it;
                                a site: how many of its units are marked, and whether it looks like a hospital
                                with none marked. Any role, for the records they reach

A unit is marked with the `clinical` tag, the mark the engine already reads (health_safety.MARKERS): its value is
the room type, one of ROOM_TYPES; "not clinical" is no tag. An imported `clinical` marker with no room type still
counts (ROOM_UNSAID). Marking is a record edit (PATCH /records): operators and admins, for the sites they reach,
each change kept with who and when in the record's edits.

On a unit that serves a clinical, lab or collection space (health_safety.serving: marked itself, its site marked,
or it supplies air to one that is), an energy-saving rule (health_safety.withheld) gives no finding, no advice and
no cost. What is already stored is kept: a finding raised before the unit was marked is left out of the findings
lists and Today, and costs nothing, while the unit stays marked (withheld_gate); taking the mark off shows it again.
A point that belongs to no unit takes its site's standing (health_safety.protected and covers), here as in the engine.

A site "looks like a hospital" when its name or its building type (primaryFunction) has one of HOSPITAL_WORDS in it.
Such a site with no unit marked says so on Today: no marking is never "no clinical rooms".
"""

from __future__ import annotations

import time
import weakref

from baler import haystack_api as ha

TAG = "clinical"  # health_safety.MARKERS: the mark the engine reads
ROOM_TYPES = ("operating theatre", "isolation room", "protective environment", "general ward", "other clinical")
NOT_CLINICAL = "not clinical"
ROOM_UNSAID = "clinical (no room type given)"
HOSPITAL_WORDS = ("hospital", "clinic", "infirmary", "surgical", "medical centre", "medical center")
BAD_VALUE = (f"{TAG} is the room a unit serves: one of {', '.join(ROOM_TYPES)}. For a unit that serves no clinical "
             f"room, take the {TAG} tag away")

# The pack rules that carry a cost but are NOT withheld on a clinical unit (health_safety.ENERGY_SAVING are), each with
# why: its fix brings the unit back to what it is set to do and never cuts air, hours or a setback. Every pack rule
# of the energy class is one or the other (tests/test_single_clinical.py walks the packs: a new one fails there until
# it is put in one of the two).
_SETPOINT = "the unit is not doing what it is set to do: the fix brings it back to its setpoint, not less air or hours"
_MISMATCH = "commanded and running disagree: an equipment or wiring fault"
_HUNTING = "a control loop swinging: retuning steadies it at its setpoint"
_PLANT = "central plant water temperatures: no change to the air or hours a room gets"
_METER = "an electrical reading: no change to any room"
KEPT_ON_CLINICAL = {
    "ahu_dat_sp": _SETPOINT, "rtu_dat_sp": _SETPOINT, "vav_flow_sp": _SETPOINT, "chw_supply_sp": _SETPOINT,
    "hw_supply_low": _SETPOINT, "ahu_cool_saturated": _SETPOINT, "ahu_mat_bounds": "a sensor reading that cannot be "
    "right: fixing it cuts nothing", "ahu_fan_mismatch": _MISMATCH, "chiller_mismatch": _MISMATCH,
    "ahu_filter": "a loaded filter: changing it brings the airflow back", "ahu_valve_hunting": _HUNTING,
    "ahu_static_hunting": _HUNTING, "ahu_fan_hunting": _HUNTING, "ahu_dat_hunting": _HUNTING,
    "vav_damper_hunting": _HUNTING, "ahu_humidity": "room air too humid: a condition to put right, not a saving",
    "ahu_humidity_low": "room air too dry: a condition to put right, not a saving", "chw_low_dt": _PLANT,
    "chw_cond_warm": _PLANT, "hw_low_dt": _PLANT, "pump_cycling": "a pump starting and stopping too often: an "
    "equipment fault", "meter_demand_spike": _METER, "meter_pf": _METER, "meter_voltage": _METER,
    "meter_register_back": _METER,
}
# words in a pack rule's name or description that mean it advises less running, less air or a setback: such a rule
# is always health_safety.ENERGY_SAVING, whatever its class
SETBACK_WORDS = ("setback", "around the clock", "overnight", "unoccupied", "schedul", "free cooling", "outside air",
                 "warm weather", "mild weather", "pinned open", "already warm", "at once")


def room_type(rec: dict | None) -> str | None:
    """The room a record says it serves: one of ROOM_TYPES, ROOM_UNSAID for the tag with no room type, None without."""
    v = (rec or {}).get(TAG)
    if v is None or v is False:
        return None
    return v if isinstance(v, str) and v in ROOM_TYPES else ROOM_UNSAID


def check_value(tags: dict | None) -> str | None:
    """Why `tags` (a record edit's set) can't be saved: a `clinical` value that is no room type; None when it can."""
    if not tags or TAG not in tags:
        return None
    v = tags[TAG]
    if v is True or (isinstance(v, dict) and v.get("_kind") == "marker") or (isinstance(v, str) and v in ROOM_TYPES):
        return None
    return BAD_VALUE


def looks_like_hospital(site: dict | None) -> str | None:
    """What makes a site look like a hospital: "its name" or "its building type"; None when nothing does."""
    def has(v):
        t = " ".join(str(v or "").lower().split())
        return any(w in t for w in HOSPITAL_WORDS)
    if has((site or {}).get("primaryFunction")):
        return "its building type"
    if has((site or {}).get("dis")):
        return "its name"
    return None


def _serving(app) -> set[str]:
    from baler.single import faults

    return faults._serving(app)  # health_safety.serving, read again only when the records change


_RULE_UNITS: weakref.WeakKeyDictionary = weakref.WeakKeyDictionary()
RULE_UNITS_TTL = 60.0  # seconds: a rule's stored decision, made in the background, is read again at least this often


def rule_units(app) -> dict[str, dict]:
    """{rule id: {"why": the not-judged reason, "units": set of equip ids its filter reaches}} for every rule (and
    periods calc) that is withheld where a unit serves a clinical, lab or collection space (health_safety.withheld,
    the engine's own stored decision: no rule code runs here). Read again when the records or the rules change, and
    at least every RULE_UNITS_TTL."""
    from baler.single import faults
    from baler.single import health_safety as hs

    rules = faults.rules_and_calcs(app)
    sig = (getattr(app.store, "generation", None),
           tuple(sorted((k, r.get("filter"), r.get("code"), r.get("pack_rule")) for k, r in rules.items())))
    got = _RULE_UNITS.get(app)
    if got and got[0] == sig and sig[0] is not None and time.monotonic() - got[2] < RULE_UNITS_TTL:
        return got[1]
    out = {}
    for rid, r in rules.items():
        why = hs.withheld(app, r) if r.get("filter") else None
        if why is None:
            continue
        try:
            pts = app.backend.read_filter(r["filter"], None)
        except Exception:  # noqa: BLE001 - a filter that can't be read reaches no unit; the rule itself fails on it
            pts = []
        units = {str(getattr(p.get("equipRef"), "id", "")).lstrip("@") for p in pts if p.get("equipRef")}
        out[rid] = {"why": why, "units": units - {""}}
    _RULE_UNITS[app] = (sig, out, time.monotonic())
    return out


def withheld_gate(app):
    """A function (rule id, subject URI, site URI) -> the not-judged reason the rule gives on that subject, or None
    where it judges it: the one test every reader of stored findings uses for a finding raised before its unit was
    marked. The subject is a unit, or a point of no unit, which takes its site's standing (health_safety.covers, as
    the engine's own check: faults._protected)."""
    from baler.single import faults
    from baler.single import health_safety as hs

    prot = faults._protected(app)
    memo: dict = {}
    rules: dict | None = None

    def gate(rule_id, subject, site=None) -> str | None:
        nonlocal rules
        if not rule_id or not subject or not hs.covers(prot, ha.uri_to_ref(subject), None,
                                                       ha.uri_to_ref(site) if site else None):
            return None
        if rule_id not in memo:
            rules = rules if rules is not None else faults.rules_and_calcs(app)
            r = rules.get(rule_id)
            memo[rule_id] = hs.withheld(app, r) if r else None
        return memo[rule_id]
    return gate


def withheld_by_rule(app, sc) -> dict[str, dict]:
    """{rule id: {units, why, says}} for each rule withheld on units the caller may see: "withheld on N clinical
    units", with the reason. A site-limited caller counts only their own sites' units."""
    from baler.single import access

    serving = _serving(app)
    out = {}
    for rid, x in rule_units(app).items():
        mine = [u for u in x["units"] & serving if not access.limited(sc) or sc.allows(ha.ref_to_uri(u))]
        if mine:
            n = len(mine)
            out[rid] = {"units": n, "why": x["why"],
                        "says": f"Withheld on {n} clinical unit{'s' if n != 1 else ''}: {x['why']}"}
    return out


def _rec(app, ref: str) -> dict | None:
    import openhay as oh

    got = app.backend.read_ids([oh.Ref(ref)])
    return got[0] if got and got[0] else None


def _ref(v) -> str | None:
    i = getattr(v, "id", None)
    return str(i).lstrip("@") if i else None


def unit(app, sc, rec: dict) -> dict:
    """What a unit's page says: the room it serves, why it counts as clinical, and the rules withheld on it."""
    from baler.single import faults
    from baler.single import health_safety as hs

    ref = _ref(rec["id"])
    room = room_type(rec)
    site = _rec(app, _ref(rec.get("siteRef"))) if rec.get("siteRef") else None
    why = []
    if room:
        why.append(f"marked {room}")
    other = [m for m in hs.MARKERS if m != TAG and rec.get(m) is not None and rec.get(m) is not False]
    if other:
        why.append("marked " + ", ".join(other))
    if site and hs.marked(site):
        why.append(f"every unit at {site.get('dis') or 'its site'} counts, from the site's own record")
    serves = ref in _serving(app)
    if serves and not why:
        why.append("it supplies air to a unit that serves a clinical, lab or collection space")
    rules = faults.rules_and_calcs(app)
    withheld = sorted(({"rule_id": rid, "rule": (rules.get(rid) or {}).get("name") or rid, "why": x["why"]}
                       for rid, x in rule_units(app).items() if ref in x["units"]), key=lambda x: x["rule"].lower()) \
        if serves else []
    if serves:
        says = (f"Serves clinical rooms ({'; '.join(why)}). Energy and setback rules are withheld here: no finding, "
                f"no advice and no cost from them" + (f" ({len(withheld)} rule{'s' if len(withheld) != 1 else ''})."
                                                       if withheld else ". None of the rules now set up reaches it."))
    else:
        says = "Not marked as serving a clinical room: every rule judges it."
    return {"kind": "unit", "id": ref, "room_type": room or NOT_CLINICAL, "serves_clinical": serves, "why": why,
            "withheld": withheld, "says": says, "room_types": [NOT_CLINICAL, *ROOM_TYPES]}


def site(app, sc, rec: dict) -> dict:
    """What a site says: its units marked, and whether it looks like a hospital with none marked."""
    from baler.single import health_safety as hs

    ref = _ref(rec["id"])
    units = [r for r in app.backend.read_filter("equip", None) if _ref(r.get("siteRef")) == ref]
    serving = _serving(app)
    marked = [r for r in units if room_type(r)]
    reached = [r for r in units if _ref(r["id"]) in serving]
    looks = looks_like_hospital(rec)
    whole = hs.marked(rec)
    if whole:
        says = (f"Every unit here ({len(units)}) counts as serving clinical rooms, from the site's own record: "
                "energy and setback rules are withheld on all of them.")
    elif marked:
        says = (f"Units marked as serving clinical rooms here: {len(marked)}. With the units that supply them air, "
                f"{len(reached)} get no energy or setback advice.")
    elif looks:
        says = (f"This site looks like a hospital ({looks}), but no unit here is marked as serving a clinical room. "
                "That does not mean there are none: until the units that serve clinical rooms are marked, they get "
                "energy and setback advice like any other. Mark each one where its record is edited (Room served).")
    else:
        says = None
    return {"kind": "site", "id": ref, "looks_like_hospital": looks, "whole_site": whole, "units": len(units),
            "marked": len(marked), "serving": len(reached), "unmarked_hospital": bool(looks and not whole and not marked),
            "says": says}


def about(app, sc, ident: str) -> dict | None:
    """unit() or site() for the record `ident` names, None for a record the caller can't see or that isn't one."""
    from baler.single import access

    uri = access.to_uri(ident)
    if access.limited(sc) and not sc.allows(uri):
        return None
    rec = _rec(app, ha.uri_to_ref(uri))
    if rec is None:
        return None
    if rec.get("site") is not None:
        return site(app, sc, rec)
    if rec.get("equip") is not None:
        return unit(app, sc, rec)
    return None


def for_today(app, site_uri: str) -> dict | None:
    """site() for Today, when there is anything to say."""
    rec = _rec(app, ha.uri_to_ref(site_uri))
    if rec is None:
        return None
    got = site(app, None, rec)
    return got if got["says"] else None


def register(app) -> None:
    from baler.single import access
    from baler.single.app import require, send_json

    @app.route("GET", "/records/clinical")
    def get_clinical(h, app, path, query, body):
        claims = require(h, app)
        if not claims:
            return
        ident = ((query.get("id") or [""])[0] or "").strip()[:500]
        if not ident:
            send_json(h, 400, {"error": "id is a unit's or a site's id"})
            return
        got = about(app, access.scope(app, claims), ident)
        if got is None:  # another site's record reads as one that doesn't exist, in the same words
            send_json(h, 404, {"error": f"no such unit or site: {ident}"})
            return
        got["can_mark"] = claims.get("role") in ("operator", "admin") and got["kind"] == "unit"
        send_json(h, 200, got)
