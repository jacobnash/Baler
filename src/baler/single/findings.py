"""
Findings: the detected fault owns its follow-up (research file 15, the §7 first version). There is no separate
ticket: a finding is the fault itself, numbered per site, with an owner, a due date, a state and a history.

One finding per equipment and rule, for good (G1). A rule firing again while it is open adds an occurrence (A1);
after "fixed" or "verified" it is the same finding, now "recurred" (A2); after "won't fix" it is counted silently
and stays closed (A3). A fixed finding is never closed by the system: once the fault has stayed clear for the
rule's clear period, on the day types it happened on and with enough data, "verified" is proposed and a person
confirms it in one click (A4). While the data is missing the clock stops and the finding says so (A5). A
connection that stops reporting is one data item for that connection, not one fault per rule (A6).

States: new, acknowledged, assigned, fixed (awaiting verification), verified, wontfix, recurred. Snooze is an
overlay (until a date), not a state; safety findings are never snoozed, capped or closed by the system.

Frozen evidence (§4.5): at creation, at a recurrence and when "verified" is proposed, the rule as it stood, the
window, the samples behind the chart, the assumptions, the data sufficiency and the cost are copied into
finding_snapshots and never recalculated. A recompute adds a dated snapshot beside them. Snapshots and the
history are append-only, and findings are never deleted: the database refuses (db.SCHEMA's triggers).

    GET   /findings?site=&state=open|closed|all       the caller's sites' findings (any role)
    POST  /findings {rule_id, equip} | {equip, title, ...}   raise one from a fault, or by hand (operator)
    GET   /findings/<id>                               the record, its snapshots and history (any role)
    PATCH /findings/<id> {class, owner_name, owner_email, owner_phone, due, action, measure, work_order}  operator
    POST  /findings/<id>/<action>  ack | assign | fixed | verify | wontfix | reopen | snooze | unsnooze |
                                   recompute                                                   operator
    POST  /findings/bulk {ids, action, ...}        ack | assign | snooze | wontfix on up to 200, each in turn  operator
"""

from __future__ import annotations

import hashlib
import json
import logging
import math
import re
import sqlite3
import time
from contextvars import ContextVar
from dataclasses import dataclass
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

from baler import hisquery as _hq  # record ids into filters: _hq.ref
from baler.single import frozen

log = logging.getLogger(__name__)
# what judgeable() and a finding's state words read, read once for a whole list (_prefetch, #472 review H4)
_PRE: ContextVar[dict | None] = ContextVar("findings_pre", default=None)

STATES = ("new", "acknowledged", "assigned", "fixed", "verified", "wontfix", "recurred")
OPEN = ("new", "acknowledged", "assigned", "recurred")
CLOSED = ("verified", "wontfix")
WORDS = {"new": "New", "acknowledged": "Acknowledged", "assigned": "Assigned",
         "fixed": "Fixed, awaiting verification", "verified": "Verified", "wontfix": "Won't fix",
         "recurred": "Recurred"}
CLASSES = ("safety", "comfort", "energy", "equipment", "data")
WONTFIX_REASONS = ("required operation or by design", "accepted by owner", "false finding (sensor or data)",
                   "duplicate", "needs vendor", "controller offline")
FALSE_FINDING = "false finding (sensor or data)"  # #534: the won't-fix reason that says the rule was wrong
# #534: how a finding raised by a rule ended, as a rule's counts and the list they open say it: confirmed (verified),
# false (won't fix: a false finding), by design or accepted (won't fix for any other reason), open (the rest: a fix
# awaiting confirmation too). One SQL expression for both (_outcome).
OUTCOMES = {"confirmed": "confirmed fixed", "false": "false finding", "other": "by design or accepted", "open": "open"}
_OUTCOME = ("CASE WHEN state = 'verified' THEN 'confirmed' WHEN state = 'wontfix' AND wontfix_reason = ? THEN 'false' "
            "WHEN state = 'wontfix' THEN 'other' ELSE 'open' END")
DUPLICATE = "duplicate"  # #406: closed for this reason, a finding names the one it duplicates (duplicate_of)
# #531: what a repair link's holder may answer besides "fixed", in its words, and the won't-fix reason it closes with
# once someone at the site confirms it: the answer alone never closes the finding (findings_handoff.claim)
CLAIMS = {"not_fault": ("not a fault", FALSE_FINDING),
          "by_design": ("by design / required operation", "required operation or by design"),
          "bad_data": ("bad sensor or data", FALSE_FINDING)}
# #484: what Assign needs besides a name, said on its form and in its refusal, in the form's own labels
REACH = "Email or Phone is required: one of the two, to reach them"
NOT_REPORTING = "data:not-reporting"
MAX_SAMPLES = 2000     # a point's samples kept with a snapshot; more are averaged into stated buckets
MAX_POINTS = 6         # points on a frozen chart
MAX_WINDOW = 7 * 86400
MAX_RECOMPUTES = 20  # recomputed snapshots a finding keeps (each is up to a few thousand samples)
EDITABLE = ("class", "owner_name", "owner_email", "owner_phone", "due", "action", "measure", "work_order")
MEASURE_KEYS = ("description", "benefits", "annual_energy", "energy_unit", "annual_cost", "implementation_cost")

# what to check first, by pack rule: specific and checkable (F16). A rule a person wrote has none until one is typed.
# #480: where it differs by the kind of unit the rule judged, {kind: text} with "" for every other kind (a zone's
# rules match a zone sensor on any unit: a rooftop unit has no box airflow or reheat); action_for() picks.
ACTIONS = {
    "ahu_dat_sp": "Compare discharge air temperature with its setpoint at the unit; check the heating and cooling valve "
                  "commands reach the actuators and the valves move.",
    "ahu_static_sp": "Check the duct static sensor tubing and the fan speed command; look for a closed fire or smoke "
                     "damper downstream.",
    "ahu_heat_cool": "Check the heating valve closes fully when commanded to 0% (leak-by or a stuck actuator), and that "
                     "the heating and cooling sequences share one setpoint with a dead band.",
    "ahu_econ_missed": "Check the outside air damper actuator strokes from minimum to fully open, and the economizer "
                       "enable and high-limit settings in the program.",
    "ahu_excess_oa": "Check the outside air damper closes to minimum when it is warm outside; check the outside air "
                     "temperature sensor reads correctly.",
    "ahu_mat_bounds": "Check the mixed air temperature sensor: location (stratification), calibration and wiring.",
    "ahu_fan_mismatch": "Check the fan's status against its command at the starter or drive: tripped overload, hand/off/"
                        "auto switch, or a failed current switch.",
    "ahu_fan_24h": "Check the unit's occupancy schedule and any operator override holding the fan on.",
    "ahu_filter": "Check the filter differential pressure and replace the filters if loaded.",
    "ahu_cool_saturated": "Check chilled water supply temperature and flow at the coil, the valve stroke, and the coil "
                          "for fouling.",
    "ahu_valve_hunting": "Check the loop's tuning (gain and integral time) and the actuator for stiction.",
    "ahu_static_hunting": "Check the static pressure loop tuning and the sensor tubing for pulsation.",
    "ahu_fan_hunting": "Check the fan speed loop tuning and the static pressure signal it follows.",
    "ahu_dat_hunting": "Check the discharge air loop tuning and the valve or damper it drives for stiction.",
    "ahu_humidity": {"ahu": "Check the cooling coil leaves air cold enough to dehumidify, and the humidifier is off.",
                     "": "Check the cooling coil leaves air cold enough to dehumidify."},
    "ahu_humidity_low": {"ahu": "Check the humidifier runs when called, has water and its valve opens, and the outside air "
                                "is not above its minimum in cold weather.",
                         "": "Check the humidity sensor against a handheld meter, and how much outside air the unit "
                             "brings in during cold weather."},
    "vav_zone_sp": {"vav": "Check the zone sensor location and reading, the box airflow against its setpoint, and the "
                           "reheat.",
                    "": "Check the zone sensor location and reading, and that the unit heats and cools when called: "
                        "its stages or valves, and its discharge air temperature."},
    "vav_zone_cold": {"vav": "Check the reheat valve opens on demand and the box minimum airflow is not too high.",
                      "": "Check the unit's heating runs when called, and the zone sensor's location and reading."},
    "vav_zone_hot": {"vav": "Check the box delivers its maximum airflow and the supply air from the air handler is cool "
                            "enough.",
                     "": "Check the unit's cooling runs when called and its discharge air is cool enough, and the zone "
                         "sensor's location and reading."},
    "vav_flow_sp": "Check the box damper actuator moves, the flow sensor tubing, and the airflow calibration factor.",
    "vav_damper_pinned": "Check whether the box is undersized for the zone, or its damper is stuck open.",
    "vav_reheat_cooling": "Check the reheat valve closes fully (leak-by) and the heating and cooling setpoints don't overlap.",
    "vav_occupied_no_flow": "Check the box damper actuator and the occupancy schedule the box follows.",
    "vav_damper_hunting": "Check the box airflow loop tuning and the actuator for stiction.",
    "vav_zone_oscillation": {"vav": "Check the zone loop tuning and whether the reheat valve cycles fully open and "
                                    "shut.",
                             "": "Check the zone loop tuning and whether the unit's heating or cooling cycles on and "
                                 "off."},
    "chw_supply_sp": "Check the chillers are running and loaded, and the chilled water setpoint and reset.",
    "chw_low_dt": "Check coil valves for ones stuck open or with bypasses open, and three-way valves bypassing.",
    "chw_cond_warm": "Check cooling tower fans and spray, the condenser water setpoint and the tower bypass.",
    "chiller_mismatch": "Check the chiller's own panel for a trip or lockout, and its flow switches.",
    "chiller_cycling": "Check the chiller's minimum run time, the chilled water setpoint dead band and loop volume.",
    "pump_cycling": "Check the pump's enable logic and minimum run time.",
    "plant_cycling_kw": "Check the equipment's staging logic and minimum run and off times.",
    "hw_supply_low": "Check the boilers fire and the hot water setpoint and reset.",
    "hw_low_dt": "Check coil valves stuck open and bypasses on the hot water loop.",
    "boiler_warm_weather": "Check the boiler's outside-air lockout setting and any demand keeping it on.",
    "boiler_cycling": "Check the boiler's minimum run time, firing rate and the loop's dead band.",
    "rtu_dat_sp": "Check the unit's compressor stages and heating run when called, and its discharge sensor.",
    "rtu_heat_cool": "Check the unit's heating and cooling setpoints don't overlap, and both stages' relays.",
    "rtu_compressor_cycling": "Check the compressor's minimum run and off times and the refrigerant charge.",
    "hp_aux_heat_mild": "Check the auxiliary heat lockout temperature and the heat pump's defrost settings.",
    "rtu_fan_24h": "Check the unit's occupancy schedule and any override holding the fan on.",
    "meter_night_load": "Walk the building after hours and list what is running; compare with the schedules.",
    "meter_demand_spike": "Look at what started at the time of the peak; stagger equipment starts.",
    "meter_pf": "Check capacitor banks and large motor loads.",
    "meter_voltage": "Check the supply voltage with the utility and the meter's wiring.",
    "meter_register_back": "Check the meter for a reset or a replacement, and its configuration.",
    "sensor_flat": "Check the sensor's wiring and whether the controller is holding its last value.",
    "sensor_temp_range": "Check the sensor's wiring and its type set in the controller.",
    "sensor_humidity_range": "Check the humidity sensor's wiring and scaling.",
}
# #566: what to take to the unit, by pack rule, as the repair link's page says it ("What to bring"). Only where the
# check first names an instrument or a part; a rule with none here (or a rule a person wrote) shows nothing.
BRING = {
    "ahu_filter": "Replacement filters of the size fitted (read it off the installed ones).",
    "ahu_static_sp": "A manometer to read the duct static pressure at the sensor.",
    "ahu_mat_bounds": "A calibrated thermometer to compare with the mixed air sensor.",
    "vav_flow_sp": "A flow hood, or a manometer with a pitot tube, to check the box airflow.",
    "sensor_flat": "A multimeter for the sensor's wiring, and a reference instrument for what it measures.",
    "sensor_temp_range": "A multimeter for the sensor's wiring, and a calibrated thermometer to compare with it.",
    "sensor_humidity_range": "A multimeter for the sensor's wiring, and a calibrated hygrometer to compare with it.",
    "meter_voltage": "A multimeter rated for the supply, to compare with the meter's reading.",
}
# a unit's kind for its advice, the most specific first (a rooftop unit may carry ahu too)
UNIT_KINDS = ("vav", "heatPump", "rtu", "fcu", "ahu", "chiller", "boiler", "pump", "meter")


def unit_kind(rec: dict | None) -> str | None:
    return next((k for k in UNIT_KINDS if (rec or {}).get(k) is not None), None)


def action_for(key: str | None, rec: dict | None) -> str | None:
    """#480: a pack rule's "Check first" for the unit it judged (`rec`, its equipment record): its kind's own
    words where they differ (ACTIONS), else the rule's one text."""
    a = ACTIONS.get(key or "")
    if isinstance(a, dict):
        return a.get(unit_kind(rec) or "") or a[""]
    return a


_SAFETY_WORDS = ("freeze", "smoke", "fire", "life safety", "pressuriz", "carbon monoxide", "refrigerant leak",
                 "gas leak", "legionella")
_COMFORT_RULES = ("vav_zone_sp", "vav_zone_cold", "vav_zone_hot", "vav_occupied_no_flow", "vav_zone_oscillation")


class FindingError(ValueError):
    def __init__(self, msg: str, status: int = 400, code: str | None = None):
        super().__init__(msg)
        self.status = status
        self.code = code  # a refusal that is about not being judged: its unit_health.REASONS code


# ------------------------------------------------------------------ small helpers

def _j(v) -> str:
    return json.dumps(v, sort_keys=True, default=str, allow_nan=False)


def _finite(v):
    if isinstance(v, float):
        return v if math.isfinite(v) else None
    if isinstance(v, dict):
        return {k: _finite(x) for k, x in v.items()}
    if isinstance(v, (list, tuple)):
        return [_finite(x) for x in v]
    return v


def settings(app) -> dict:
    from baler.single import site_settings

    pre = _PRE.get()
    if pre is not None:  # read once for a whole list (_prefetch)
        if "settings" not in pre:
            pre["settings"] = site_settings.get(app, "findings")
        return pre["settings"]
    return site_settings.get(app, "findings")


def rule_settings(app, rule_id: str | None) -> dict:
    """The clear period and class for a rule's findings: its own (finding_rules) over the site's (findings)."""
    from baler.single import site_settings

    base = settings(app)
    own = (site_settings.get(app, "finding_rules") or {}).get(rule_id or "") or {}
    return {"clear_days": own.get("clear_days", base["clear_days"]),
            "clear_coverage": own.get("clear_coverage", base["clear_coverage"]),
            "class": own.get("class"), "source": "set for this rule" if own else "the site's default"}


def _records(app, uris) -> dict[str, dict]:
    import openhay as oh

    from baler import haystack_api as ha

    uris = [u for u in dict.fromkeys(uris) if u and u.startswith("urn:")]
    if not uris:
        return {}
    got = app.backend.read_ids([oh.Ref(ha.uri_to_ref(u)) for u in uris])
    return {u: r for u, r in zip(uris, got) if r}


def _ref_uri(v) -> str | None:
    from baler import haystack_api as ha

    i = getattr(v, "id", None)
    return ha.ref_to_uri(i) if i else None


def _dis(rec, fallback="") -> str:
    return str((rec or {}).get("dis") or fallback)


def site_tz(app, site: str | None) -> str:
    from baler.single import ranges

    pre = _PRE.get()
    if pre is not None and site in pre["tz"]:  # read once for a whole list (_prefetch)
        return pre["tz"][site]
    try:
        got = ranges.zone_of(app, [site] if site else None)
    except Exception:  # noqa: BLE001 - a site with no zone reads in the install's
        got = "UTC"
    if pre is not None:
        pre["tz"][site] = got
    return got


def site_short(app, site: str | None) -> str:
    """A site's short name, for a finding number shown beside other sites' (F-1 is per site): its shortName tag,
    else its name without the words every site's name starts with ("Demo Hospital", "Demo Office": "Hospital",
    "Office"), as few of its words as tell it apart from every other site ("Demo Hospital", "Demo Office",
    "Acme Plant": "Demo Hospital", "Demo Office", "Acme"). Two that would still read the same (two sites of one
    name) each get their site id after it: "Alpha Campus (alpha)", "Alpha Campus (alpha2)"."""
    key = app.store.generation
    cached = getattr(app, "_site_short", None)  # per app, per graph generation
    if cached is None or cached[0] != key:
        try:
            from baler import haystack_api as ha

            recs = {ha.ref_to_uri(r["id"].id): r for r in app.backend.read_filter("site", None)}
        except Exception:  # no graph: the number alone, this time (not cached: the next read tries again)
            log.warning("findings: site names not readable", exc_info=True)
            return ""
        words = {u: str(r.get("dis") or u.rsplit(":", 1)[-1]).split() for u, r in recs.items()}
        common = 0
        if len(words) > 1:
            while all(len(w) > common + 1 for w in words.values()) and \
                    len({w[common].lower() for w in words.values()}) == 1:
                common += 1
        rest = {u: w[common:] for u, w in words.items()}

        def short(u):  # the fewest leading words that no other site's name shares; else the whole name
            for k in range(1, len(rest[u]) + 1):
                cand = " ".join(rest[u][:k]).lower()
                if not any(" ".join(r[:k]).lower() == cand for v, r in rest.items() if v != u):
                    return " ".join(rest[u][:k])
            return " ".join(words[u]) or u
        out = {u: str(recs[u].get("shortName") or short(u)) for u in words}
        same: dict[str, list] = {}
        for u, n in out.items():
            same.setdefault(n.lower(), []).append(u)
        for us in same.values():  # two sites that would read the same (the same name): each with its own id
            if len(us) > 1:
                for u in us:
                    out[u] = f"{out[u]} ({u.rsplit(':', 1)[-1]})"
        cached = (key, out, {u: str(r.get("dis") or u.rsplit(":", 1)[-1]) for u, r in recs.items()})
        app._site_short = cached
    return cached[1].get(site or "", "")


def site_name(app, site: str | None) -> str:
    """#405: a site's name, as a list that mixes sites says it on each row (read with site_short's names)."""
    site_short(app, site)
    cached = getattr(app, "_site_short", None)
    return cached[2].get(site or "", "") if cached else ""


def local(ts: float | None, tz: str, seconds: bool = False) -> str | None:
    """A time as the site reads it, with its zone named (R2): "2026-12-24 07:42 EST" (seconds: "07:42:05 EST")."""
    if ts is None:
        return None
    d = datetime.fromtimestamp(ts, ZoneInfo(tz))
    return d.strftime("%Y-%m-%d %H:%M:%S " if seconds else "%Y-%m-%d %H:%M ") + (d.tzname() or tz)


def connector_of(point_uri: str) -> str:
    """The connection a point comes in through: urn:point:<kind>/<name>/... -> "<kind>/<name>"."""
    tail = point_uri.split(":", 2)[-1]
    parts = tail.split("/")
    return "/".join(parts[:2]) if len(parts) > 2 else parts[0]


def connector_name(key: str) -> str:
    kind, _, name = key.partition("/")
    word = {"fbf": "BACnet driver connection", "haystack": "Haystack source", "calc": "computed points",
            "opcua": "OPC UA connection", "snmp": "SNMP connection", "sql": "SQL source", "obix": "oBIX connection"}
    return f"{word.get(kind, kind + ' connection')} {name}".strip() if name else word.get(kind, kind)


def system_words(n: int) -> str:
    """The System line's words for n data and connection items: Today's (findings_morning), and the Findings list's
    (systemWords in static/findings.js says the same: change them together)."""
    if not n:
        return "Data and connections: nothing to look at"
    return f"{n} data or connection problem{'s' if n != 1 else ''} (not counted in the building's faults or units)"


def connection_title(app, site: str, key: str, points: list[str]) -> str:
    """#398: a data and connection item named after the thing it is, never an internal id or counter: "Weather for
    <site>", "<what is computed> output for <site>" (a calc's or a script's points, by their names), "<the
    connection's name> connection" (BACnet, a Haystack source, a field connection, by the name a person gave it).
    One it cannot name otherwise keeps connector_name's words."""
    kind, _, name = key.partition("/")
    where = _dis(_records(app, [site]).get(site)) if site else ""
    at = f" for {where}" if where else ""
    if kind == "weather":
        return f"Weather{at}"
    if kind in ("calc", "computed", "derived"):
        recs = _records(app, sorted(set(points)))
        # never the site twice ("Demo Hospital QA4 del A output for Demo Hospital"), nor one "(…, retired)" each
        names = {_dis(recs.get(u)) for u in points} - {""}
        names = sorted({n[len(where) + 1:] if where and n.startswith(where + " ") else n for n in names})
        if not names:
            return f"Computed points{at}"
        tails = {m.group(0) if (m := re.search(r" \([^()]*\)$", n)) else "" for n in names}
        tail = tails.pop() if len(tails) == 1 and len(names) > 1 else ""
        names = [n.removesuffix(tail) for n in names] if tail else names
        what = " and ".join(names) if len(names) <= 2 else f"{names[0]}, {names[1]} and {len(names) - 2} more"
        return f"{what}{tail} output{at}"
    own = None
    try:
        if kind == "fbf" and name == app.windrow.settings().get("site"):
            own = "BACnet"
        elif kind == "haystack":
            from baler.single import sources

            with app.pool.connection() as conn:
                own = next((n for (n,) in conn.execute("SELECT name FROM haystack_sources") if sources._key(n) == name),
                           None)
        elif kind != "fbf":
            with app.pool.connection() as conn:
                row = conn.execute("SELECT name FROM field_connections WHERE kind = ? AND key = ?", (kind, name)).fetchone()
            own = row[0] if row else None
    except Exception:  # named as before, never not at all
        log.exception("findings: naming %s", key)
    return f"{own} connection" if own else connector_name(key)


def actor_of(app, claims: dict) -> dict:
    """Who a signed-in caller is, by name where their account has one (a confirmation is by name). An API key is
    kind "key", named as every audit names it (edit._who), with no email: its subject is a key id, not a person."""
    from baler.single import edit

    if claims.get("kind") == "api_key":
        return {"who": edit._who(app, claims) or "unknown caller", "email": None, "kind": "key",
                "role": claims.get("role"), "sub": claims.get("sub")}  # sub: the same-caller check, never shown
    u = app.accounts.get_user(claims.get("sub")) or {}
    email = u.get("email") or claims.get("email")
    name = u.get("display_name") or email or edit._who(app, claims) or "unknown caller"
    return {"who": name, "email": email, "kind": "user", "role": claims.get("role"),
            "sub": claims.get("sub")}  # sub: the same-person check (recorded_sub), never shown


SYSTEM = {"who": "Baler", "email": None, "kind": "system", "role": None, "sub": None}
# a finding sync made, once, from a fault that had already cleared when findings arrived on the database (sync)
HISTORY = "found in past readings when findings were first set up"
# #396: a finding sync made from the periods a rule pack's replay found in the stored history (alarms.backfill: a
# pack switched on, a site's catch-up, a replay by hand), on a fresh install and an upgraded one alike. Never
# notified, never new, never a recurrence
REPLAYED = "found in past readings when its checks were switched on"
# #389: the words main said them in, as "created" events stored before then hold them: read as the words above
SAID_BEFORE = {"found in history when findings started": HISTORY,
               "found in stored history when its rule pack was switched on": REPLAYED}
TOUCH_S = 900  # a replayed period this close to another of the same point (a replay's step) is the same fault


# ------------------------------------------------------------------ what a finding is about

def all_rules(app) -> dict:
    from baler.single import faults

    return faults.rules_and_calcs(app)


def classify(app, rule: dict | None, rule_id: str | None) -> str:
    """F13: safety, comfort, energy cost, equipment risk, data. A rule's class set under finding_rules wins."""
    from baler.single import calc_quality

    own = rule_settings(app, rule_id).get("class")
    if own:
        return own
    if rule_id == NOT_REPORTING or (rule or {}).get("pack_rule") in calc_quality.HEALTH:
        return "data"
    text = f"{(rule or {}).get('name') or ''} {(rule or {}).get('description') or ''}".lower()
    if any(w in text for w in _SAFETY_WORDS):
        return "safety"
    if (rule or {}).get("pack_rule") in _COMFORT_RULES or "zone too" in text or "comfort" in text:
        return "comfort"
    from baler.single import fault_cost

    if (rule or {}).get("cost_per_hour") or (rule or {}).get("pack_rule") in fault_cost.MODELS:
        return "energy"
    return "equipment"


def inputs_on(app, rule: dict | None, subject: str) -> list[dict] | None:
    """#456: every input a rule pack's rule reads beside its target (rule_packs.inputs: its sib() reads and every
    frame helper that reads another point), checked on unit `subject`: each {"input" (words), "filters", "status":
    present | missing | not applicable | not checked, "reason", "blocks": its absence means the rule can't judge
    (an optional component's: the rule doesn't apply)}.
    Missing only when checked and not found; an optional component the unit lacks is "not applicable"; one the graph
    can't read, or the code doesn't write out, "not checked"; a source another stands in for (the site's outside air,
    the fan status for occupancy) is missing without blocking, the other named. A pack's "needs" are words for
    people (#452), never run as a filter. None: not a pack rule's finding on a unit, nothing checked."""
    from baler import haystack_api as ha
    from baler.single import rule_packs

    key = (rule or {}).get("pack_rule")
    if key not in rule_packs.RULES or not subject.startswith("urn:equip"):
        return None
    code = (rule or {}).get("code") or rule_packs.RULES[key]["code"]
    wanted = rule_packs.inputs(code)
    ref = _hq.ref(ha.uri_to_ref(subject))
    unit: list = []

    def where(on):
        """(the tag and ref a point of this input is found by), or None: nothing it could be on."""
        if on == "own":
            return "equipRef", ref
        if not unit:
            unit.append((app.backend.read_filter(f"id=={ref}", 1) or [{}])[0])
        rec = unit[0]
        sup = rec.get("airRef") or rec.get("ahuRef")  # airRef wins where both are set (alarms._air_of)
        if on == "site":
            return ("siteRef", _hq.ref(rec["siteRef"].id)) if getattr(rec.get("siteRef"), "id", None) else None
        own_air = any(rec.get(m) is not None for m in ("ahu", "rtu", "airHandlingEquip"))
        if on == "air" and (own_air or not getattr(sup, "id", None)):
            return "equipRef", ref  # its own, where it has no air handler or is one itself (alarms._status_key)
        return ("equipRef", _hq.ref(sup.id)) if getattr(sup, "id", None) else None

    rows = []
    for w in wanted:
        row = {"input": w["input"], "filters": w["filters"], "status": "present", "reason": None, "blocks": False}
        if w["unread"]:
            row.update(status="not checked", reason=w["unread"], blocks=w["blocks"])
        else:
            try:
                at = where(w["on"])
                found = at is not None and any(
                    app.backend.read_filter(f"point and {at[0]}=={at[1]} and ({flt})", 1) for flt in w["filters"])
            except Exception as exc:  # noqa: BLE001 - said on the evidence: not checked
                log.info("rule inputs: %s on %s not checked: %s", w["input"], subject, exc)
                row.update(status="not checked", reason="the points could not be read", blocks=w["blocks"])
                rows.append((w, row))
                continue
            if not found:
                row.update(status="missing", blocks=w["blocks"], reason=w["if_missing"] or (
                    "no air handler is linked to it (airRef or ahuRef)" if at is None and w["on"] == "supplier" else
                    "no site is set on it" if at is None else None))
                if w["optional"]:
                    row.update(status="not applicable", reason=rule_packs.not_applicable_reason(w["optional"]))
        rows.append((w, row))
    # a source another stands in for: missing without blocking where some other source of it is there
    for w, row in rows:
        if row["status"] == "missing" and not w["alone"] and w["alt"]:
            there = [r["input"] for x, r in rows if r is not row and set(x["alt"]) & set(w["alt"]) and r["status"] == "present"]
            if there:
                row.update(blocks=False, reason=f"{' and '.join(there)} read instead")
    return [r for _, r in rows]


def needs_on(app, rule: dict | None, subject: str) -> tuple[list[str], list[str]]:
    """#452, #456: (missing, not checked), in words, of the inputs a rule pack's rule can't judge without on unit
    `subject` (inputs_on). A filter the graph can't read is "not checked", never "missing"."""
    got = inputs_on(app, rule, subject) or []
    return ([r["input"] for r in got if r["status"] == "missing" and r["blocks"]],
            [r["input"] for r in got if r["status"] == "not checked"])


def _pack_rule(key: str | None) -> dict:
    from baler.single import rule_packs

    for p in rule_packs.PACKS:
        for r in p["rules"]:
            if r["key"] == key:
                return r
    return {}


def location_of(app, equip_rec: dict | None, site_dis: str) -> str:
    """F3: building, then floor and room where the equipment's record says."""
    parts = [site_dis] if site_dis else []
    rec = equip_rec or {}
    refs = [_ref_uri(rec.get(t)) for t in ("floorRef", "spaceRef")]
    named = _records(app, [r for r in refs if r])
    for r in refs:
        if r and r in named:
            parts.append(_dis(named[r]))
    for t in ("floor", "room"):
        v = rec.get(t)
        if isinstance(v, str) and v.strip():
            parts.append(f"{t} {v.strip()}")
    return ", ".join(parts)


def unit_facts(app, f: dict) -> list[dict]:
    """#532: the unit's location, make, model and serial number as its record holds them now (the tagging file's
    columns, the record editor's fields): [{tag, label, value or None}]. Only the finding's own unit, and only
    while it is on the finding's site: a unit moved to another site since says nothing of that site."""
    import openhay as oh

    from baler.single.tagtable import UNIT_FACTS

    subject = f.get("subject") or ""
    rec = _records(app, [subject]).get(subject) if subject.startswith("urn:equip") else None
    if rec is not None and _ref_uri(rec.get("siteRef")) != (f.get("site") or None):
        rec = None
    out = []
    for tag, label in UNIT_FACTS.items():
        v = (rec or {}).get(tag)
        v = v.strip() if isinstance(v, str) else f"{v.val:g}" if isinstance(v, oh.Number) else ""  # a marker: none
        out.append({"tag": tag, "label": label, "value": v or None})
    return out


def unit_words(facts: list[dict]) -> str:
    """#532: the facts in one line: "Location: roof, north end. Make: ... Serial number: not recorded."; none of
    them: said once."""
    if not any(x["value"] for x in facts):
        return "Location, make, model and serial number: not recorded."
    return " ".join(f"{x['label']}: {x['value'] or 'not recorded'}." for x in facts)


# ------------------------------------------------------------------ frozen evidence

def _bucket(ts, vals, n: int):
    """More than n samples: averaged into n equal time buckets (said in the snapshot, never silent)."""
    import numpy as np

    edges = np.linspace(ts[0], ts[-1] + 1, n + 1)
    idx = np.clip(np.searchsorted(edges, ts, side="right") - 1, 0, n - 1)
    out_t, out_v = [], []
    for k in range(n):
        m = idx == k
        if m.any():
            v = vals[m]
            v = v[~np.isnan(v)]
            out_t.append(int(ts[m][0]))
            out_v.append(float(v.mean()) if len(v) else None)
    return out_t, out_v, int((edges[1] - edges[0]) / 1000)


def _series(conn, uri: str, a: float, b: float) -> dict:
    """A point's samples in [a, b): ms times, values (null = no value), the interval, gaps and coverage."""
    import numpy as np

    from baler.single import history

    ts, vals = history.read_arrays(conn, uri, int(a * 1000), int(b * 1000))
    if not isinstance(vals, np.ndarray):  # text values: not drawn
        return {"t": [], "v": [], "interval_s": None, "gaps": [], "coverage": 0.0, "kind": "text", "n": len(ts)}
    v = vals.astype(np.float64)
    out = {"n": len(ts), "kind": "bool" if vals.dtype == bool else "number"}
    if len(ts) == 0:
        return {**out, "t": [], "v": [], "interval_s": None, "gaps": [[a, b]], "coverage": 0.0}
    d = np.diff(ts) / 1000.0
    interval = float(np.median(d)) if len(d) else None
    g = max(3 * (interval or 0), 600.0)
    gaps = []
    if ts[0] / 1000 - a > g:
        gaps.append([a, ts[0] / 1000])
    for i in np.nonzero(d > g)[0].tolist():
        gaps.append([ts[i] / 1000, ts[i + 1] / 1000])
    if b - ts[-1] / 1000 > g:
        gaps.append([ts[-1] / 1000, b])
    missing = sum(y - x for x, y in gaps)
    out.update({"interval_s": interval, "gaps": [[round(x), round(y)] for x, y in gaps],
                "coverage": round(max(0.0, 1 - missing / max(b - a, 1)), 4)})
    if len(ts) > MAX_SAMPLES:
        t2, v2, step = _bucket(ts, v, MAX_SAMPLES)
        out.update({"t": t2, "v": v2, "averaged_s": step})
    else:
        out.update({"t": ts.tolist(), "v": [None if math.isnan(x) else float(x) for x in v.tolist()]})
    return out


def _role(rec: dict) -> str:
    for tag, word in (("sp", "setpoint"), ("cmd", "output"), ("sensor", "measured")):
        if tag in rec:
            return word
    return "value"


def _evidence_points(app, subject: str, flagged: list[str]) -> list[tuple[str, dict, str]]:
    """The points a frozen chart shows: the flagged ones, then the same equipment's setpoints, outputs and sensors
    measuring the same thing, up to MAX_POINTS."""
    from baler import haystack_api as ha

    recs = _records(app, flagged)
    out = [(u, recs.get(u) or {}, "flagged") for u in flagged[:MAX_POINTS]]
    if not subject.startswith("urn:") or subject in flagged:
        return out
    try:
        sibs = app.backend.read_filter(f"point and his and equipRef=={_hq.ref(ha.uri_to_ref(subject))}", 200)
    except Exception:  # noqa: BLE001
        sibs = []
    kinds = {k for r in recs.values() for k in ("temp", "pressure", "flow", "humidity", "power", "speed", "valve",
                                                   "damper", "fan") if k in r}
    scored = []
    for r in sibs:
        u = ha.ref_to_uri(r["id"].id)
        if u in flagged:
            continue
        same = sum(1 for k in kinds if k in r)
        scored.append((-(same * 10 + (5 if "sp" in r else 3 if "cmd" in r else 1)), str(r.get("dis") or u), u, r))
    for _s, _d, u, r in sorted(scored)[: max(0, MAX_POINTS - len(out))]:
        out.append((u, r, _role(r)))
    return out


def _rule_as_judged(app, rule: dict | None, rule_id: str | None, subject: str, site: str | None = None) -> dict:
    """F4: the rule, version, thresholds, delays and gates in force (its code, or its calc's definition and the
    parameter overrides on this equipment)."""
    if rule_id == NOT_REPORTING:
        s = settings(app)
        return {"id": rule_id, "name": "Not reporting", "version": "built in",
                "thresholds": f"no reading for {s['not_reporting_minutes']} minutes (site setting findings."
                              "not_reporting_minutes)"}
    r = rule or {}
    out = {"id": rule_id, "name": r.get("name") or rule_id, "severity": r.get("severity"), "filter": r.get("filter"),
           "code": r.get("code"), "form": r.get("form"), "lookback_min": r.get("lookback_min"),
           "pack_rule": r.get("pack_rule"), "description": r.get("description"),
           "cost_per_hour": r.get("cost_per_hour")}
    pack = _pack_rule(r.get("pack_rule"))
    if pack:
        out["pack"] = {"key": pack["key"], "as_shipped": pack["code"] == r.get("code"),
                       "needs": pack.get("needs") or []}
    cid = r.get("calc_id") or (int(rule_id[5:]) if (rule_id or "").startswith("calc:") and rule_id[5:].isdigit()
                               else None)
    if cid:
        with app.pool.connection() as conn:
            row = conn.execute("SELECT c.version, v.definition, v.saved_at FROM calcs c JOIN calc_versions v ON "
                               "v.calc_id = c.id AND v.version = c.version WHERE c.id = ?", (int(cid),)).fetchone()
            params = conn.execute("SELECT param, scope, scope_ref, value, at FROM calc_params WHERE calc_id = ? "
                                  "ORDER BY param", (int(cid),)).fetchall()
        if row:
            out.update({"calc_id": int(cid), "version": row[0], "definition": json.loads(row[1]),
                        "version_saved_at": row[2]})
        from baler.single import access

        mine = {subject, site or ""}  # never another site's or equipment's overrides (they'd be frozen here)
        out["overrides"] = [{"param": p, "scope": s, "on": ref, "value": json.loads(v) if v else v, "set_at": at}
                            for p, s, ref, v, at in params
                            if s in ("portfolio", "equipType") or access.to_uri(ref) in mine]
    else:
        out["version"] = "rule " + hashlib.sha256((r.get("code") or "").encode()).hexdigest()[:10]
    return out


def tune_link(app, f: dict, claims: dict | None) -> dict | None:
    """#572: where the rule that raised a finding is tuned for its site, for a reader who may change that (an
    admin: the rules and their per-site settings are admins'); None for anyone else, a finding raised by hand, a
    data item, or a rule that is gone. A rule moved to a periods calc has per-site settings (the calc's parameters,
    opened on this site); a rule on Alarms has none yet (#528): its link opens the rule, and says so."""
    from urllib.parse import urlencode

    from baler import haystack_api as ha

    rid = f.get("rule_id")
    if (claims or {}).get("role") != "admin" or not rid or f.get("kind") in ("manual", "data") or rid == NOT_REPORTING:
        return None
    from baler.single import faults

    r = faults.rules_and_calcs(app, only={rid}).get(rid)
    cid = (r or {}).get("calc_id") or (int(rid[5:]) if rid.startswith("calc:") and rid[5:].isdigit() else None)
    if cid:
        q = urlencode({"calc": int(cid), "site": ha.uri_to_ref(f["site"]) if f.get("site") else ""})
        return {"href": f"#calcs/periods?{q}", "words": f"Tune this rule for {site_name(app, f['site'])}",
                "per_site": True}
    if r is None:
        return None
    return {"href": f"#alarms/rule?{urlencode({'id': rid})}", "words": "Open this rule",
            "per_site": False, "missing": "This rule has no settings for one site yet: a change to it applies at "
                                          "every site"}


def _tariff_text(tariff: dict) -> str:
    return (f"{tariff.get('name') or 'tariff'}: " + ", ".join(
        f"{k} {tariff[k]}" for k in ("rate", "elec_rate", "gas_rate", "demand_rate", "currency") if tariff.get(k)
    )) if tariff else "no tariff"


def costs(app, fs: list[dict], now: float, period: tuple | None = None, pricer=None) -> list[dict]:
    """#478: each finding's cost, in the order given: the cost of its whole fault, from its start (fault_dates: each
    f's "start", its first period's) to its end or now, said with that period; or with `period` (start, end) the
    cost over that period, a dashboard's range, the same figure fault history and the faults tile give for it. Priced
    by faults.priced, the one function every cost page reads, over the stored fault periods (one read of the alarms
    for the whole list). Not costed only for a true reason, said: its class carries no cost, it was raised by hand,
    its rule has no cost model, its site has no tariff (or no rate, or no size), or no fault period of it is stored."""
    from baler import haystack_api as ha
    from baler.single import fault_cost, faults

    pricer = pricer or fault_cost.Pricer(app)
    out: list[dict | None] = []
    keys, todo = [], []
    gate = None
    for i, f in enumerate(fs):
        site = f.get("site") or None
        tariff = pricer.tariff(ha.uri_to_ref(site)) if site else {}
        base = {"tariff": _tariff_text(tariff)}
        if f.get("class") in ("safety", "comfort", "data"):
            out.append({"costed": False, "why": f"{f['class']} findings carry no cost"})
            continue
        if "withheld" not in f:  # #408: one not through public() or withhold(): the gate, once for the list
            gate = gate or withheld_gate(app)
        if f["withheld"] if "withheld" in f else gate(f):  # #408: no cost on it
            out.append({"costed": False, "why": COST_WITHHELD})
            continue
        if f.get("kind") == "manual" or not f.get("rule_id"):
            out.append({**base, "costed": False, "why": "raised by hand: no rule, so no cost model to cost it"})
            continue
        tl = f.get("timeline") or {}
        end = None if tl.get("on", f.get("occurring")) else tl.get("end", f.get("last_seen"))
        a, b = period if period else (f.get("start") or f["first_seen"], now if end is None else min(end, now))
        b = max(a, b)
        eq = ha.uri_to_ref(f["subject"])
        keys.append((f["rule_id"], eq, a, b))
        todo.append((i, f, eq, a, b, end, base))
        out.append(None)
    subjects = {f["subject"] for _i, f, *_x in todo}
    pts = {u for u, (e, _s) in _point_map(app).items() if e in subjects} if subjects else set()
    zones: dict = {}

    def zone(site):
        return zones[site] if site in zones else zones.setdefault(site, site_tz(app, site))
    # #476 review H4: the per-day figure Today ranks by is the past week's cost over 7 days, the same window for
    # every fault (7 days of the site's clock, ending now): the part of each fault's cost from then on, worked out
    # in the same pricing pass as its whole cost (a fault wholly inside the week: its whole cost)
    w0s = {i: _days_before(now, zone(f.get("site") or None), 7) for i, f, *_x in todo} if period is None else {}
    got = faults.priced(app, keys, pricer, pts, week_from={(f["rule_id"], eq): w0s[i] for i, f, eq, a, b, *_x in todo
                                                           if i in w0s and a < w0s[i] < b})
    week = {}
    for i, f, eq, a, b, end, base in todo:
        if i in w0s:
            row = got.get((f["rule_id"], eq))
            week[i] = (w0s[i], row if a >= w0s[i] else (row or {}).get("week") if a < w0s[i] < b else None)
    for i, f, eq, a, b, end, base in todo:
        site = f.get("site") or None
        tz = zone(site)
        # #476: the site calendar's closed days and holidays in the period (said, and not counted as representative)
        shut, closed = pricer.closed_in(ha.uri_to_ref(site), [[a, b]]) if site and b > a else ([], [])
        open_days = (b - a - sum(y - x for x, y in shut)) / 86400
        out[i] = _cost_of(f, got.get((f["rule_id"], eq)), a, b, end if not period else b, tz,
                          {**base, **_calendar_words(closed), "open_days": round(open_days, 2)}, week.get(i))
    return out


def _days_before(now: float, tz: str | None, n: int) -> float:
    """The moment n days of the site's clock before now (a clock change between: still n calendar days)."""
    from datetime import timedelta

    z = ZoneInfo(tz or "UTC")
    d = datetime.fromtimestamp(now, z).replace(tzinfo=None) - timedelta(days=n)
    return d.replace(tzinfo=z).timestamp()


def _rate_digits(hours: float, cost: float) -> int:
    """#476 review M2: the fewest decimals (4 or more) of a rate that, times the hours as printed, gives the cost to
    the cent: a formula's own arithmetic is the figure."""
    h = round(hours, 3)
    for d in range(4, 12):
        if h and round(h * round(cost / h, d), 2) == round(cost, 2):
            return d
    return 12


def _arith(parts: list[tuple], cur: str) -> str:
    """Each part as hours x rate = amount (cents always shown), then their sum: [(label, hours, amount)]."""
    cu = f" {cur}" if cur else ""
    out = []
    for label, h, c in parts:
        if h:
            d = _rate_digits(h, c)
            out.append(f"{label}{h:,.3f} h x {c / h:,.{d}f}{cu}/h = {c:,.2f}{cu}")
        else:
            out.append(f"{label}0.000 h = 0.00{cu}")
    total = sum(round(c, 2) for _l, _h, c in parts)
    return "; ".join(out) + (f"; together {total:,.2f}{cu}" if len(parts) > 1 else "")


REPRESENTATIVE_DAYS = 28  # #476: a yearly figure only from at least this many days the site calendar has open


def _calendar_words(closed: list[dict]) -> dict:
    """#476: the finding says when the site calendar marks its period closed."""
    if not closed:
        return {}
    days = "; ".join(f"{d['date']} ({d['kind']}{': ' + d['label'] if d.get('label') else ''})" for d in closed[:31])
    more = f" and {len(closed) - 31} more" if len(closed) > 31 else ""
    return {"closed_days": closed, "calendar": f"the site calendar marks {len(closed)} day{'s' if len(closed) != 1 else ''}"
                                              f" of this period closed or a holiday: {days}{more}"}


def _week_of(week: tuple | None, cur: str, tz: str) -> dict:
    """#476 review H4: the past week's figure Today ranks by: {"per_day", "per_day_words"}; none without priced
    hours in the past 7 days."""
    if not week:
        return {"per_day": None, "per_day_words": None}
    w0, row = week
    hp = (row or {}).get("hours_priced", (row or {}).get("hours")) or 0
    if not row or row.get("cost") is None or hp <= 0:
        return {"per_day": None, "per_day_words": f"no priced fault hours in the past 7 days (from {local(w0, tz)})"}
    from baler.single.dashboards import _fmt  # the shared money formatter

    cu = f" {cur}" if cur else ""
    pd_ = round(row["cost"] / 7, 2)
    return {"per_day": pd_, "per_day_words": f"{_fmt(pd_)}{cu} a day over the past 7 days ({_fmt(row['cost'])}{cu} "
                                            f"from {local(w0, tz)})"}


def _cost_of(f: dict, row: dict | None, a: float, b: float, end: float | None, tz: str, base: dict,
             week: tuple | None = None) -> dict:
    """A finding's cost dict from fault history's row over a..b: what every page shows of it, with its period.
    #476: the hours actually priced (a fault of running when it should be off: those outside the unit's schedule),
    a range where hours have no occupancy data, a yearly figure only from a representative period, and (review H4)
    a per-day figure from the past week only. The formula's own arithmetic is the figure (review M2): its amounts
    keep their cents; the other words use the shared money formatter."""
    from baler.single.dashboards import _fmt

    when = {"start": a, "end": end, "start_local": local(a, tz), "end_local": local(end, tz) if end is not None else None,
            "on": end is None, "at": b, "at_local": local(b, tz)}
    # an open fault's period ends at the moment it was worked out, said as such (a frozen copy never says "now")
    when["words"] = (f"from {when['start_local']} to {when['end_local']}" if end is not None
                     else f"from {when['start_local']} to {when['at_local']} (still in fault then)")
    base = {**base, "period": when}
    if row is None:
        return {**base, "costed": False, "per_day": None,
                "why": f"no fault period of this rule on this equipment is stored {when['words']}"}
    if row.get("finding_class") == "health and safety":
        return {**base, "costed": False, "per_day": None, "why": "a health and safety finding: not costed, by design"}
    cur = row.get("currency") or ""
    cu = f" {cur}" if cur else ""
    if row.get("cost") is None:
        rng = row.get("cost_range")
        return {**base, "costed": False, "per_day": None, "why": row.get("not_costed") or "not costed",
                "hours": row["hours"],
                **({"range": rng, "schedule": row.get("schedule"), "currency": cur,
                    "hours_unknown": row.get("hours_unknown"), "hours_priced": row.get("hours_priced"),
                    "text": f"between {_fmt(rng[0])} and {_fmt(rng[1])}{cu} {when['words']}"} if rng else {})}
    days = max((b - a) / 86400, 1 / 24)
    hp = row.get("hours_priced", row["hours"])
    if row.get("cost_parts"):
        parts = [(f"{p['what']} ", p["hours"], p["cost"]) for p in row["cost_parts"]]
    else:
        parts = [("", row["hours"], row["hours"] * row["exact_per_hour"] if row.get("exact_per_hour") is not None
                  else row["cost"])]
    arith = _arith(parts, cur)
    if row.get("cost_shared_with"):  # the energy counted under another fault comes off, said and subtracted
        full = round(sum(round(c, 2) for _l, _h, c in parts), 2)
        arith += (f"; less {full - row['cost']:,.2f}{cu} of its energy counted under "
                  f"{', '.join(row['cost_shared_with'])} ({row['cost_shared_hours']:,.3f} h) = {row['cost']:,.2f}{cu}")
    hours = (f"{hp:,.3f} h priced, of {row['hours']:,.3f} h in fault {when['words']} ({row['hours_in_schedule']:,.3f} h "
             f"inside the unit's schedule not priced; {row['schedule']})" if "hours_in_schedule" in row
             else f"{hp:,.3f} h priced, of {row['hours']:,.3f} h in fault {when['words']} (priced only while the "
                  f"unit's cooling command reads on)" if "hours_priced" in row  # #618
             else f"{row['hours']:,.3f} h in fault {when['words']}")
    formula = f"{hours}: {arith}" + "".join(f" ({x})" for x in row.get("season_left") or [])
    open_days = base.get("open_days", days)
    year = round(row["cost"] / days * 365, 2) if open_days >= REPRESENTATIVE_DAYS else None
    text = (f"counted under {', '.join(row.get('cost_shared_with') or [])} {when['words']}"
            if row.get("cost_counted_elsewhere") else f"{_fmt(row['cost'])}{cu} {when['words']}")
    year_words = (f"{_fmt(year)}{cu} a year, from {open_days:.0f} days the site calendar has open" if year is not None
                  else f"no yearly figure: {open_days:.1f} days of this period are not marked closed, and a year is "
                       f"worked out only from {REPRESENTATIVE_DAYS} or more; the cost so far is {text}")
    basis = row.get("cost_basis") or ""
    return {**base, "costed": True, "currency": cur, "cost": row["cost"], "cost_below_cent": row.get("cost_below_cent"),
            **_week_of(week, cur, tz), "per_year": year, "year_words": year_words, "hours": row["hours"],
            "hours_priced": round(hp, 3), "days": round(days, 2), "cost_per_hour": row["cost_per_hour"],
            "exact_per_hour": row.get("exact_per_hour"), "basis": basis,
            "estimated": not (row.get("season_measured") or "measured" in basis),
            "partial": row.get("partial"), "shared_with": row.get("cost_shared_with"),
            "counted_elsewhere": bool(row.get("cost_counted_elsewhere")),  # all of it under another fault's
            "shared_hours": row.get("cost_shared_hours"), "formula": formula, "text": text,
            # #476 review L3: what a role that may not see rates gets in the formula's place
            "formula_no_rate": f"{hours}: {row['cost']:,.2f}{cu}",
            **({"schedule": row["schedule"]} if row.get("schedule") else {}),
            **({"season_left": row["season_left"]} if row.get("season_left") else {}),
            **({"left_out": row["left_out"]} if row.get("left_out") else {})}


def with_costs(app, outs: list[dict], now: float) -> list[dict]:
    """#478: public() findings with their cost now (costs(): the whole fault, with its period) as "cost"; the cost
    frozen in their evidence, worked out at the time over that evidence's window, is kept apart as
    "cost_as_captured" and never rewritten."""
    for o, c in zip(outs, costs(app, outs, now)):
        if "cost" in o and "cost_as_captured" not in o:
            o["cost_as_captured"] = o["cost"]
        o["cost"] = c
    return outs


def _alarm_rows(app, rule_id: str, points: list[str], a: float, b: float, valid_only: bool = False) -> list[tuple]:
    """valid_only: the periods judged on valid inputs (the stored flag, fault_validity), the building faults."""
    if not points:
        return []
    with app.pool.connection() as conn:
        return conn.execute(
            f"SELECT rule_id, point_uri, opened_at, cleared_at, backfilled, id FROM alarms WHERE rule_id = ? AND "
            f"point_uri IN ({','.join('?' * len(points))}) AND opened_at < ? AND coalesce(cleared_at, 1e18) > ? "
            "AND (? = 0 OR inputs_valid = 1)", (rule_id, *points, b, a, int(bool(valid_only)))).fetchall()


def _store(conn, fid: int, kind: str, now: float, who, body: str, digest: str, event_id: int) -> int:
    """Freeze what the finding is judged with into a new snapshot (never an update): F4, F6, F7, F11, F12, F14.
    event_id: the finding_events row that produced it, written just before it in the same transaction, whose
    detail names the snapshot's checksum ("evidence"); snapshots() presents a snapshot as evidence only when that
    event is there and matches (PRODUCED_BY)."""
    return frozen.create(conn, "finding_snapshots", fid, kind, now, who, body, digest, event_id)


def _cost_window(first_seen: float, now: float) -> tuple[float, float]:
    """The window a snapshot's cost is read over, as before #470: first seen, less a quarter of the time since (3 h at
    least), to now, at most MAX_WINDOW. Kept for the cost (#478 is its own fix): the chart has its own window."""
    a = first_seen - max(3 * 3600, 0.25 * max(now - first_seen, 0))
    return max(a, now - MAX_WINDOW), now


def chart_series(app, f: dict, flagged: list[str], a: float, b: float) -> tuple[list[dict], list[list[float]]]:
    """The series of a finding's points over a..b and its fault periods there (shaded): the building faults only
    (judged on valid inputs, OP-1): a part judged on stale data is never its evidence, its hours or its times (a
    split period's stale start included)."""
    from baler import haystack_api as ha

    pts = _evidence_points(app, f["subject"], flagged) if f["kind"] != "data" else \
        [(u, r, "flagged") for u, r in _records(app, flagged).items()][:MAX_POINTS * 3]
    rows = _alarm_rows(app, f["rule_id"], flagged, a, b, valid_only=True) if f.get("rule_id") else []
    series = []
    with app.pool.connection() as conn:
        for uri, rec, role in pts:
            s = _series(conn, uri, a, b)
            unit = rec.get("unit")
            series.append({"point": uri, "ref": ha.uri_to_ref(uri), "dis": _dis(rec, uri.rsplit("/", 1)[-1]),
                           "unit": str(unit) if unit else None, "role": role, **s})
    faults_in = sorted([[max(o, a), min(c if c is not None else b, b)] for _r, _p, o, c, *_x in rows
                        if min(c if c is not None else b, b) > max(o, a)])
    return series, faults_in


def _no_readings(series: list[dict], a: float, b: float, tz: str) -> str | None:
    """Said where a chart would be when none of the flagged points has a reading stored in its window."""
    main = [x for x in series if x["role"] == "flagged"]
    if main and any(x["n"] for x in main):
        return None
    names = ", ".join(x["dis"] for x in main) or "the flagged points"
    return f"no readings of {names} are stored from {local(a, tz)} to {local(b, tz)}: no chart of this period"


def latest_period(app, f: dict, now: float) -> dict | None:
    """The finding's most recent fault period (fault_dates.finding): what its chart covers (#470)."""
    from baler.single import fault_dates

    if not f.get("id") or f.get("kind") in ("manual", "data") or not f.get("rule_id"):
        return None
    return fault_dates.finding(app, f, now, full=False)["latest"]


def evidence(app, f: dict, kind: str, now: float, window: tuple | None = None,
             flagged: list[str] | None = None, period: dict | None = None) -> tuple[str, str]:
    """The snapshot's body (JSON) and its SHA-256, read but not stored. Its chart covers `period` (#470: the most
    recent fault period, fault_dates.chart_window), else the finding's latest one; `window`, when given, is both the
    chart's and the cost's. Otherwise the cost is the whole fault's so far (#478: costs(), from its start to its end
    or now), said with its period; the evidence's sufficiency is read over its own window (_cost_window)."""
    from baler.single import fault_dates

    rules = all_rules(app)
    rule = rules.get(f["rule_id"]) if f.get("rule_id") else None
    tz = site_tz(app, f["site"] or None)
    flagged = flagged or (_snap_points(app, f["id"]) if f.get("id") else []) or []
    cost_period = window
    whole = dict(f)  # the fault as costs() reads it: its start, and its end or still on
    if f.get("id") and f.get("kind") not in ("manual", "data") and f.get("rule_id"):
        tl = fault_dates.finding(app, f, now, full=False)
        whole.update(start=tl["start"], timeline={"on": tl["on"], "end": tl["end"]})
    elif period:
        whole.update(start=period["start"], timeline={"on": period["end"] is None, "end": period["end"]})
    cost_window = window or _cost_window(f["first_seen"], now)
    if window is None:
        period = period or latest_period(app, f, now)
        window = fault_dates.chart_window(period["start"], period["end"], now) if period else cost_window
    a, b = window
    series, faults_in = chart_series(app, f, flagged, a, b)
    ca, cb = cost_window
    s = settings(app)
    cfg = rule_settings(app, f.get("rule_id"))
    # the evidence's sufficiency ("Data: not judged", the export's doubtful count) is read over the window it was
    # read over before #470, as the cost is: no figure or count changes meaning here (#478 is the window's own fix)
    judged_on = series if (ca, cb) == (a, b) else chart_series(app, f, flagged, ca, cb)[0]
    main = [x for x in judged_on if x["role"] == "flagged"]
    cov = min((x["coverage"] for x in main), default=0.0)
    checked = inputs_on(app, rule, f["subject"])
    inputs = checked or []
    missing = [r["input"] for r in inputs if r["status"] == "missing" and r["blocks"]]
    unchecked = [r["input"] for r in inputs if r["status"] == "not checked"]
    not_applicable = [r["reason"] for r in inputs if r["status"] == "not applicable" and r["blocks"]]
    if not main or all(x["n"] == 0 for x in main):
        outcome = "not judged: no readings from the flagged point in the window"
    elif cov < s["clear_coverage"]:
        outcome = f"not judged: readings cover {cov:.0%} of the window (at least {s['clear_coverage']:.0%} needed)"
    elif missing:
        outcome = "not judged: " + ", ".join(missing) + " missing"
    elif unchecked:
        outcome = "not judged: " + ", ".join(unchecked) + " not checked"
    elif not_applicable:
        outcome = "; ".join(dict.fromkeys(not_applicable))
    else:
        outcome = "judged"
    sufficiency = {"points": [{"dis": x["dis"], "present": x["n"] > 0, "interval_s": x["interval_s"],
                               "samples": x["n"], "coverage": x["coverage"],
                               "first": local(x["t"][0] / 1000, tz) if x["t"] else None,
                               "last": local(x["t"][-1] / 1000, tz) if x["t"] else None} for x in judged_on],
                   "missing": missing, "not_checked": unchecked, "inputs": checked, "coverage": cov, "outcome": outcome,
                   **({"over": {"start_local": local(ca, tz), "end_local": local(cb, tz)}} if (ca, cb) != (a, b) else {})}
    # #478: the whole fault's cost so far (or over the window given), worked out now and frozen as worked out now
    tariff_cost = costs(app, [whole], now, period=cost_period)[0]
    assumptions = [
        {"what": "time zone", "value": tz, "source": "the site record's tz tag, else the install's"},
        {"what": "clear period before \"verified\" is proposed",
         "value": f"{cfg['clear_days']} days, {cfg['clear_coverage']:.0%} coverage, on the fault's day types",
         "source": f"{cfg['source']} (ours, not from a standard)"},
        {"what": "not reporting after", "value": f"{s['not_reporting_minutes']} minutes", "source": "site setting (ours)"},
    ]
    if tariff_cost.get("basis"):
        assumptions.append({"what": "cost per hour", "value": f"{tariff_cost['cost_per_hour']} {tariff_cost['currency']}",
                            "source": tariff_cost["basis"]})
    if tariff_cost.get("costed"):  # the hours the figure prices, and its arithmetic (#478)
        assumptions.append({"what": "hours priced", "value": f"{tariff_cost['hours_priced']:.3f} h "
                                                             f"{tariff_cost['period']['words']}",
                            "source": f"fault history's periods of this rule on this equipment: {tariff_cost['formula']}"})
        assumptions.append({"what": "a year", "value": tariff_cost["year_words"],
                            "source": f"only from a period of at least {REPRESENTATIVE_DAYS} days the site calendar has "
                                      "open (ours, not from a standard)"})
    if tariff_cost.get("calendar"):  # #476: the site calendar has the period closed: said
        assumptions.append({"what": "site calendar", "value": tariff_cost["calendar"], "source": "the site calendar"})
    assumptions.append({"what": "tariff", "value": tariff_cost.get("tariff") or "no tariff", "source": "Energy, tariffs"})
    ev = _finite({
        "kind": kind, "captured_at": now, "captured_at_local": local(now, tz), "tz": tz,
        "rule": _rule_as_judged(app, rule, f.get("rule_id"), f["subject"], f.get("site")),
        "window": {"start": a, "end": b, "start_local": local(a, tz), "end_local": local(b, tz),
                   "first_seen": local(f["first_seen"], tz), "last_seen": local(f["last_seen"], tz)},
        **({"period": {"start": period["start"], "end": period["end"], "start_local": local(period["start"], tz),
                       "end_local": local(period["end"], tz), "start_known": period["start_known"],
                       "words": fault_dates.words(period["start"], period["start_known"], tz)}} if period else {}),
        **({"no_readings": _no_readings(series, a, b, tz)} if _no_readings(series, a, b, tz) else {}),
        "series": series, "faults": faults_in, "assumptions": assumptions, "sufficiency": sufficiency,
        "cost": tariff_cost, "flagged": flagged})
    return frozen.seal(ev)


def _snap_points(app, fid: int) -> list[str]:
    pre = _PRE.get()
    if pre is not None and fid in pre["snap"]:  # read once for a whole list (_prefetch)
        return pre["snap"][fid]
    with app.pool.connection() as conn:
        rows = conn.execute("SELECT DISTINCT point_uri FROM finding_occurrences WHERE finding_id = ? ORDER BY point_uri",
                            (fid,)).fetchall()
        if rows:
            return [r[0] for r in rows]
        row = conn.execute("SELECT evidence FROM finding_snapshots WHERE finding_id = ? ORDER BY id LIMIT 1",
                           (fid,)).fetchone()
    return json.loads(row[0]).get("flagged") or [] if row else []


# ------------------------------------------------------------------ the record

COLS = ("id", "site", "number", "kind", "rule_id", "subject", "title", "equip_dis", "location", "class", "state",
        "snooze_until", "owner_name", "owner_email", "owner_phone", "due_at", "action", "measure", "correction",
        "wontfix_reason", "work_order", "first_seen", "last_seen", "occurring", "occurrences", "recurrences", "silent",
        "fixed_at", "fixed_by", "check_state", "verified_at", "verified_by", "created_at", "created_by", "updated_at",
        "duplicate_of")


def _row(r) -> dict:
    d = dict(zip(COLS, r))
    for k in ("measure", "correction", "check_state"):
        d[k] = json.loads(d[k]) if d[k] else None
    d["occurring"] = bool(d["occurring"])
    return d


def load(app, fid: int) -> dict | None:
    with app.pool.connection() as conn:
        r = conn.execute(f"SELECT {', '.join(COLS)} FROM findings WHERE id = ?", (fid,)).fetchone()
    return _row(r) if r else None


def event(conn, fid: int, actor: dict, action: str, frm: str | None, to: str | None, note: str | None = None,
          detail: dict | None = None, now: float | None = None) -> int:
    """One line of the finding's history (append-only); its id."""
    return conn.execute("INSERT INTO finding_events (finding_id, at, who, who_kind, action, from_state, to_state, note, "
                        "detail) VALUES (?,?,?,?,?,?,?,?,?) RETURNING id",
                        (fid, now or time.time(), actor["who"], actor["kind"], action, frm, to, note,
                         _j(detail) if detail else None)).fetchone()[0]


def _create(app, *, site: str, kind: str, rule_id: str | None, subject: str, title: str, equip_dis: str,
            location: str, cls: str, first_seen: float, last_seen: float, occurring: bool, actor: dict, now: float,
            action: str | None = None, flagged: list[str] | None = None, occ: list[tuple] = (),
            from_history: bool | str = False) -> int:
    """The finding, its occurrences, its "created" event and its creation snapshot, all or none: the evidence is
    read first, so a finding never exists without its frozen evidence. from_history: found in history (True:
    HISTORY, or the words to say, REPLAYED), said on its "created" event."""
    draft = {"id": None, "site": site, "kind": kind, "rule_id": rule_id, "subject": subject, "class": cls,
             "first_seen": first_seen, "last_seen": last_seen}
    body, digest = evidence(app, draft, "creation", now, flagged=flagged,
                            period=_period_of(app, occ, rule_id) if kind != "manual" else None)
    with app.pool.connection() as conn, conn.transaction():
        number = conn.execute("SELECT coalesce(max(number), 0) + 1 FROM findings WHERE site = ?", (site,)).fetchone()[0]
        fid = conn.execute(
            "INSERT INTO findings (site, number, kind, rule_id, subject, title, equip_dis, location, class, state, "
            "action, first_seen, last_seen, occurring, occurrences, created_at, created_by, updated_at, pack_rule) "
            "VALUES (?,?,?,?,?,?,?,?,?,'new',?,?,?,?,?,?,?,?,(SELECT pack_rule FROM rules WHERE id = ?)) RETURNING id",
            (site, number, kind, rule_id, subject, title[:300], equip_dis, location, cls, action, first_seen, last_seen,
             int(occurring), max(1, len(occ)), now, actor["who"], now, rule_id)).fetchone()[0]
        for aid, uri, opened, *rest in occ:  # rest: (when its fault began[, where a period found in history ended,
            # whether it ran to its replay's end])
            conn.execute("INSERT OR IGNORE INTO finding_occurrences (finding_id, alarm_id, point_uri, opened_at, seen_at, "
                         "ended, to_end, counted) VALUES (?,?,?,?,?,?,?,'counted')",
                         (fid, aid, uri, opened, now, rest[1] if len(rest) > 1 else None,
                          int(bool(rest[2])) if len(rest) > 2 else 0))
        _recount(conn, fid)
        if from_history is True:
            from_history = HISTORY
        ev = event(conn, fid, actor, "created", None, "new", note=from_history or None,
                   detail={"rule": rule_id, "subject": subject, "evidence": digest,
                           **({"from_history": True} if from_history else {})}, now=now)
        _store(conn, fid, "creation", now, actor["who"], body, digest, ev)
    return fid


def _period_of(app, occ, rule_id: str | None, held: list | None = None) -> dict | None:
    """#470: the most recent fault period among occurrences about to be stored (occ: (alarm id, point, start,
    began[, ended, ran to its replay's end])) and those a finding holds (_held): the one that ended last (one on
    now first), with when it began and whether that is known (fault_dates)."""
    from baler.single import fault_dates

    if not occ and not held:
        return None
    ids = [o[0] for o in occ]
    with app.pool.connection() as conn:
        live = {i: c for i, c in conn.execute(
            f"SELECT id, cleared_at FROM alarms WHERE id IN ({','.join('?' * len(ids))})", ids)} if ids else {}
        cands = []
        for o in occ:
            end = o[4] if len(o) > 4 else live.get(o[0], o[2])
            cands.append((o[0], o[1], o[2], end))
        for h in held or []:  # [alarm id, point, start, end (1e18: on), ended, to_end, folded into]
            cands.append((h[0], h[1], h[2], None if h[3] >= 1e17 else h[3]))
        if not cands:
            return None
        aid, uri, start, end = max(cands, key=lambda c: (c[3] if c[3] is not None else 1e18, c[2]))
        row = fault_dates._row_at(conn, (rule_id,), uri, start)
        if row is None:
            row = conn.execute(f"SELECT {fault_dates.ROW} FROM alarms a WHERE a.id = ?", (aid,)).fetchone()
            if row is not None and row[3] != start:
                row = None
        ok = bool(row) and fault_dates.known(conn, [row])[row[0]]
    return {"start": start, "end": end, "on": end is None, "start_known": ok}


# ------------------------------------------------------------------ keeping findings in step with the faults

def _point_map(app) -> dict[str, tuple[str | None, str | None]]:
    """Every his point: (equip uri, site uri), cached until the graph changes."""
    key = (id(app.store), app.store.generation)
    got = _MAP.get("k")
    if got and got[0] == key:
        return got[1]
    out = {}
    for r in app.backend.read_filter("point and his", None):
        from baler import haystack_api as ha

        out[ha.ref_to_uri(r["id"].id)] = (_ref_uri(r.get("equipRef")), _ref_uri(r.get("siteRef")))
    _MAP["k"] = (key, out)
    return out


_MAP: dict = {}


def reporting(app, now: float) -> dict:
    """Which points are not reporting (no reading for not_reporting_minutes): {point uri: last reading or None},
    with the map of points to equipment and site."""
    limit = now - settings(app)["not_reporting_minutes"] * 60
    pm = _point_map(app)
    last = {}
    with app.pool.connection() as conn:
        uris = list(pm)
        for i in range(0, len(uris), 500):
            part = uris[i:i + 500]
            for uri, ms in conn.execute(f"SELECT uri, last_ts FROM points WHERE uri IN ({','.join('?' * len(part))})",
                                        part):
                last[uri] = ms / 1000 if ms is not None else None
    stale = {u: last.get(u) for u in pm if last.get(u) is None or last[u] < limit}
    return {"map": pm, "last": last, "stale": stale, "limit": limit}


def _occurred(app, fid: int, actor: dict, now: float, alarm_ids: list[tuple], conn, recur_ev=None,
              seen: float | None = None, cont: dict | None = None, widen: list = (), first: float | None = None,
              snap: tuple | None = None, folds: list = ()) -> str | None:
    """A1/A2/A3: a fault fired again on an existing finding. Runs inside the caller's write transaction and reads
    the state there, so a person's change made a moment before is never overwritten. Returns "recurred" when it
    reopened a fixed or verified finding (only for a fault that began after the fix: a period written for the
    past is an occurrence, not a recurrence). alarm_ids: (alarm id, point, opened, began[, ended]); one with
    `ended` is a period found in stored history (#396): held, counted, never a recurrence. cont: live alarms that
    go on from a period it holds (the same fault), {row: the row it is folded into}: held, never counted again. widen: (alarm id, start, end) of
    occurrences a period found in history shows reaching further (never narrower), and whether it then ran to
    its replay's end; first: where a fault found in
    history began (its first seen moves back to it). snap: the evidence (body, checksum) read for its new window,
    stored with the "history" event. folds: (row, into) of occurrences a wider period found in history bridged:
    folded into the one kept, which no longer counts them (_plan)."""
    f = _row(conn.execute(f"SELECT {', '.join(COLS)} FROM findings WHERE id = ?", (fid,)).fetchone())
    new = []  # (opened, began, found in history): began (where a split period's fault began, sync) decides a
    # recurrence only; every time shown or stored for it is the valid part's own opened time, never before its
    # first valid evaluation
    cont = cont or {}
    for aid, uri, opened, *rest in alarm_ids:
        ended = rest[1] if len(rest) > 1 else None
        # how it is counted (counted; silent on a won't-fix finding; the recurrence, below): _recount
        how = "none" if aid in cont else "silent" if f["state"] == "wontfix" else "counted"
        if conn.execute("INSERT OR IGNORE INTO finding_occurrences (finding_id, alarm_id, point_uri, opened_at, "
                        "seen_at, ended, to_end, folded_into, counted) VALUES (?,?,?,?,?,?,?,?,?)",
                        (fid, aid, uri, opened, now, ended, int(bool(rest[2])) if len(rest) > 2 else 0,
                         cont.get(aid), how)).rowcount \
                and aid not in cont:
            new.append((opened, rest[0] if rest else opened, ended is not None, aid))
    wide = 0
    for aid, a, e, to_end in widen:  # the same occurrence, longer than was known: start earlier, end later,
        # never narrower (a live one's end is its alarm's)
        wide += conn.execute(
            "UPDATE finding_occurrences SET opened_at = min(opened_at, ?), to_end = CASE WHEN ended < ? THEN ? ELSE "
            "to_end END, ended = CASE WHEN ended IS NULL THEN NULL ELSE max(ended, ?) END WHERE finding_id = ? AND "
            "alarm_id = ? AND (opened_at > ? OR ended < ?)", (a, e, int(bool(to_end)), e, fid, aid, a, e)).rowcount
    # one fault, not two: the rows a wider period bridged, and every row folded into them, are the kept one's now.
    # The rows stay (their alarms, notifications and mutes are untouched). The kept one is counted if any of them
    # was (else silent): _recount then counts it once. A recurrence stays one, folded or not: a fix that did not
    # hold is not undone by history showing the fault never stopped
    merged = 0
    for aid, into in folds:
        merged += bool(conn.execute("UPDATE finding_occurrences SET folded_into = ? WHERE finding_id = ? AND "
                                    "(alarm_id = ? OR folded_into = ?)", (into, fid, aid, aid)).rowcount)
    for into in {i for _a, i in folds}:
        conn.execute(
            "UPDATE finding_occurrences SET counted = CASE WHEN counted = 'recurrence' THEN counted ELSE (SELECT CASE "
            "WHEN sum(o.counted IN ('recurrence', 'counted')) THEN 'counted' WHEN sum(o.counted = 'silent') THEN "
            "'silent' ELSE 'none' END FROM finding_occurrences o WHERE o.finding_id = ? AND (o.alarm_id = ? OR "
            "o.folded_into = ?)) END WHERE finding_id = ? AND alarm_id = ?", (fid, into, into, fid, into))
    past = [o for o, _b, h, _a in new if h]
    early = min([*past, *([first] if first is not None else []), *(w[1] for w in widen)], default=None)
    if not new and not wide and not merged and not (early is not None and early < f["first_seen"]):
        return None
    _recount(conn, fid)
    if past or wide or merged or (early is not None and early < f["first_seen"]):
        # said in its history; a first seen only ever moves earlier, to where a period found began
        tz = site_tz(app, f["site"] or None)
        said = []
        if past:
            said.append(f"{len(past)} period{'' if len(past) == 1 else 's'} found in past readings")  # #389
        if wide:
            said.append(f"{wide} period{'' if wide == 1 else 's'} it holds found longer in past readings")
        if merged:
            said.append(f"{merged} occurrence{'' if merged == 1 else 's'} it held found in past readings to be "
                        f"part of {'another' if merged == 1 else 'others'} (a longer period bridging them): one "
                        f"fault, counted once")
        note = "; ".join(said) or "found in past readings to have begun earlier"
        to = f["first_seen"]
        if early is not None and early < f["first_seen"]:
            to = early
            conn.execute("UPDATE findings SET first_seen = ? WHERE id = ?", (early, fid))
            note += f"; first seen moved from {local(f['first_seen'], tz)} to {local(early, tz)}"
        ev = event(conn, fid, SYSTEM, "history", f["state"], f["state"], note=note + " (not notified)", now=now,
                   detail={"periods": len(past), "widened": wide, "merged": merged, "first_seen_from": f["first_seen"],
                           "first_seen_to": to, **({"evidence": snap[1]} if snap else {})})
        if snap:  # the cost and evidence over its new window
            _store(conn, fid, "history", now, "Baler", *snap, ev)
    if f["state"] == "wontfix":  # A3: ignore means ignore; counted silently (its rows: silent)
        conn.execute("UPDATE findings SET last_seen = max(last_seen, ?), updated_at = ? WHERE id = ?",
                     (seen or now, now, fid))
        return None
    # a period found in history is never a recurrence, nor reopens anything: it was read from history already stored
    after = [(o, a) for o, b, past, a in new if f["fixed_at"] and b > f["fixed_at"] and not past]
    if f["state"] in ("fixed", "verified") and after:  # A2: the same finding, recurred; its first row the recurrence
        when, aid = min(after)
        conn.execute("UPDATE finding_occurrences SET counted = 'recurrence' WHERE finding_id = ? AND alarm_id = ?",
                     (fid, aid))
        _recount(conn, fid)
        conn.execute("UPDATE findings SET state = 'recurred', last_seen = ?, check_state = NULL, updated_at = ? WHERE "
                     "id = ?", (now, now, fid))
        ev = event(conn, fid, actor, "recurred", f["state"], "recurred",
                   note=f"fired again {local(when, site_tz(app, f['site'] or None))}",
                   detail={"reversal_at": when, **({"evidence": recur_ev[1]} if recur_ev else {})}, now=now)
        if recur_ev:
            _store(conn, fid, "recurrence", now, "Baler", *recur_ev, ev)
        return "recurred"
    # seen: when its faults were last seen (sync: the clear time of faults found in history), never moved back
    conn.execute("UPDATE findings SET last_seen = max(last_seen, ?), updated_at = ? WHERE id = ?",
                 (seen or now, now, fid))
    return None


def _recount(conn, fid: int) -> None:
    """A rule finding's counts, from its occurrence rows as they stand (in the caller's transaction): occurrences
    (counted and recurrences), silent (counted while it was won't-fix), each unfolded row once (a row folded into
    another is part of that one's fault, never counted itself); recurrences, every recurrence row, folded or not
    (a fix that did not hold stays counted when history shows the fault never stopped). Never kept by adding and taking away, so never adrift of the
    rows. (The not-reporting data items count stops, not rows: kept as they are.)"""
    conn.execute(
        "UPDATE findings SET occurrences = max(1, (SELECT count(*) FROM finding_occurrences WHERE finding_id = ? AND "
        "folded_into IS NULL AND counted IN ('counted', 'recurrence'))), silent = (SELECT count(*) FROM "
        "finding_occurrences WHERE finding_id = ? AND folded_into IS NULL AND counted = 'silent'), recurrences = "
        "(SELECT count(*) FROM finding_occurrences WHERE finding_id = ? AND counted = 'recurrence') WHERE id = ? AND "
        "kind != 'manual' AND rule_id != ?", (fid, fid, fid, fid, NOT_REPORTING))


# a period sync reads, and when its fault BEGAN: a period split where its inputs became valid (fault_validity)
# began where the stale-judged one it continues did. The split is no clear: never "cleared and came back" (A2)
_ALARM_COLS = ("a.rule_id, a.point_uri, a.opened_at, a.cleared_at, a.backfilled, a.id, a.inputs_valid, "
               "coalesce((SELECT p.opened_at FROM alarms p WHERE p.id = a.continues), a.opened_at), a.cleared_why")


def sync(app, now: float | None = None) -> dict:
    """Bring findings up to date with the alarm list and the data: new findings, occurrences, recurrences, the
    not-reporting items, and the verification check on fixed findings. Idempotent; run every minute. Each minute
    reads only the alarms new since the last run (and the open ones no finding holds yet)."""
    from baler import haystack_api as ha
    from baler.single import calc_quality, fault_validity, faults

    now = now or time.time()
    s = settings(app)
    rules = all_rules(app)
    rep = reporting(app, now)  # for the data items and the clear check only: never whether a fault is held
    since = now - s["new_since_days"] * 86400
    # the stored flag (fault_validity): written when a period is stored; any period still without one is written
    # here, from the readings around when it began, before anything below reads it
    fault_validity.stamp_pending(app, since, now)
    from baler.single import fault_dates

    fault_dates.fill(app)  # #475: when each began, for any period stored by a path that decided nothing (once)
    out = {"created": 0, "occurrences": 0, "recurred": 0, "proposed": 0, "failed": 0}
    # #396: the rule pack rules. The periods their replays found in the stored history (back-filled) that cleared
    # within new_since_days are faults found in history (REPLAYED), on a fresh install and an upgraded one alike.
    # Not a data-health rule's (a sensor that flatlined last week is not a building fault, nor reporting now)
    packs = {rid for rid, r in rules.items() if r.get("pack_rule") and classify(app, r, rid) != "data"}
    with app.pool.connection() as conn:
        seen = int((conn.execute("SELECT v FROM meta WHERE k = 'findings_alarm_seen'").fetchone() or ["0"])[0])
        before = int((conn.execute("SELECT v FROM meta WHERE k = 'findings_from_alarm'").fetchone() or ["0"])[0])
        # the alarms new since the last run, in one statement with the newest id (one snapshot: none is skipped).
        # A replay's periods that cleared before new_since_days are fault history only: never read (a year's
        # replay is not loaded to be dropped)
        got = conn.execute(
            f"WITH m AS (SELECT max(id) AS top FROM alarms) SELECT m.top, {_ALARM_COLS} FROM m LEFT JOIN alarms a ON "
            "a.id > ? AND (a.backfilled = 0 OR a.cleared_at IS NULL OR a.cleared_at > ?) ORDER BY a.id",
            (seen, since)).fetchall()
        newest = got[0][0] if got and got[0][0] is not None else seen
        fresh = [r[1:] for r in got if r[6] is not None]
        # open faults judged on valid inputs no finding holds yet (one failed to be made, say): looked at again
        held_back = conn.execute(
            f"SELECT {_ALARM_COLS} FROM alarms a WHERE "
            "id <= ? AND cleared_at IS NULL AND inputs_valid = 1 AND NOT EXISTS (SELECT 1 FROM finding_occurrences o "
            "WHERE o.alarm_id = a.id)", (seen,)).fetchall()
        # once, on a database a sync before OP-1's fix read: the recent cleared faults it dropped because their
        # unit was not reporting when it read them (it went by the unit's state then, not the fault's own data)
        if not conn.execute("SELECT 1 FROM meta WHERE k = 'findings_rescan_judged'").fetchone():
            held_back += conn.execute(
                f"SELECT {_ALARM_COLS} FROM alarms a WHERE "
                "id <= ? AND id > ? AND cleared_at > ? AND backfilled = 0 AND inputs_valid = 1 AND NOT EXISTS (SELECT "
                "1 FROM finding_occurrences o WHERE o.alarm_id = a.id)", (seen, before, since)).fetchall()
            conn.execute("INSERT OR IGNORE INTO meta (k, v) VALUES ('findings_rescan_judged', ?)", (str(now),))
        # once, when findings first arrive on a database that already has alarms (findings_from_alarm, db.Pool):
        # every cleared fault judged on valid inputs that cleared within new_since_days becomes a finding with its
        # real dates, "found in history when findings started" (HISTORY). Read only: no alarm is written, so the
        # notify cursor (notify.owed, which reads the alarms and notify_log) sees nothing new from it
        history = {}
        if before and not conn.execute("SELECT 1 FROM meta WHERE k = 'findings_history_taken'").fetchone():
            history = {r[5]: r for r in conn.execute(
                f"SELECT {_ALARM_COLS} FROM alarms a WHERE id <= ? AND cleared_at > ? AND backfilled = 0 AND "
                "inputs_valid = 1 AND NOT EXISTS (SELECT 1 FROM finding_occurrences o WHERE o.alarm_id = a.id)",
                (before, since)).fetchall()}
        # #396, once, on a database whose rule packs were replayed before this: the replayed periods this sync
        # passed over then (id <= seen) are read as a fresh install's are, so both hold the same findings
        replays: list = []
        replays_due = not conn.execute("SELECT 1 FROM meta WHERE k = 'findings_replays_taken'").fetchone()
        if replays_due and packs and seen:
            replays = conn.execute(
                f"SELECT {_ALARM_COLS} FROM alarms a WHERE id <= ? AND backfilled = 1 AND cleared_at > ? AND "
                "inputs_valid = 1 AND NOT EXISTS (SELECT 1 FROM finding_occurrences o WHERE o.alarm_id = a.id)",
                (seen, since)).fetchall()
    history_failed = replays_failed = False
    replay_ids = {r[5] for r in replays}
    top = max(seen, newest)  # the watermark is the newest id there was when the new ones were read
    health = {rid for rid, r in rules.items() if r.get("pack_rule") == "sensor_stale"}
    # OP-1: every fault still open is held, however it was stored (a period a calc or a backfill wrote that is
    # still open now is a fault now). A cleared one becomes a finding only if it was stored after findings arrived
    # on this database (findings_from_alarm, db.Pool): the history before is not read again.
    # A6 and OP-1: only a fault judged on valid inputs is a building fault (the stored flag, r[6]), whatever its
    # unit's state is now; one judged on stale data is the connection's data item's to say
    # The exceptions are the faults found in history: the back-fill above (history), the recent cleared ones, once,
    # when findings arrive; and a rule pack's replayed periods that cleared within new_since_days (#396)
    rows = list({r[5]: r for r in fresh + held_back + list(history.values()) + replays}.values())

    def replayed(r) -> bool:
        return bool(r[4]) and r[3] is not None and r[0] in packs and r[3] > since
    rows = [r for r in rows if r[0] not in health and r[6] == 1 and (
        r[3] is None or r[5] in history or replayed(r) or (r[5] > before and not r[4] and r[3] > since))]
    past_ids = set(history) | {r[5] for r in rows if replayed(r)}  # faults found in history: silent, never new
    groups: dict[tuple, list] = {}
    if rows:
        start = max(min(r[2] for r in rows), now - 2 * 86400)  # grouping needs the faults, not months of pricing
        if past_ids:  # found in history: every fault read, back to new_since_days, is grouped (none dropped)
            start = min(r[2] for r in rows)
        summary = faults.summarize(app, [r[:5] + (r[5],) for r in rows], start, now, rules)
        by_point: dict = {}
        for r in rows:
            by_point.setdefault((r[0], r[1]), []).append(r)
        for g in summary["rows"]:
            subject = ha.ref_to_uri(g["equip"]) if g["equip"] else ha.ref_to_uri(g["point_ids"][0])
            pids = {ha.ref_to_uri(p) for p in g["point_ids"]}
            members = [x for (rid, uri), xs in by_point.items() if rid == g["rule_id"] and uri in pids for x in xs]
            groups[(g["rule_id"], subject)] = [g, members]
        # a point summarize didn't list (it lists 20 a group): its own group by its equipment
        grouped = {m[5] for _g, ms in groups.values() for m in ms}
        for r in rows:
            if r[5] not in grouped:
                e = rep["map"].get(r[1], (None, None))[0]
                key = (r[0], e or r[1])
                if key in groups:
                    groups[key][1].append(r)
    runs_after: dict = {}  # (rule, time, site): when the switch-on of a replay that stopped then finished (_reach)
    for (rule_id, subject), (g, members) in groups.items():
        # rows holds only faults judged on valid inputs: positive evidence, held whatever the unit's state is now;
        # judgeable() then says whether the finding can be judged NOW (an overlay, never this)
        if not members:
            continue
        rule = rules.get(rule_id) or {}

        def reach(e, to_end, uri, rid=rule_id):
            return _reach(app, rid, e, to_end, runs_after, rep["map"].get(uri, (None, None))[1] or "")
        # #396: the periods found in history, one fault per point where they touch (TOUCH_S: however many replays
        # they came in), and the live faults they run into: one fault, the live one's, from where the first began
        runs = _runs([m for m in members if m[5] in past_ids])
        live = [m for m in members if m[5] not in past_ids]
        joins = {x[5]: [r for r in runs if _touch(x[1], x[2], x[3] if x[3] is not None else 1e18, False, r, reach)]
                 for x in live}
        joined = {id(r) for rs in joins.values() for r in rs}
        occ = [(x[5], x[1], min([x[2], *(r["a"] for r in joins[x[5]])]), x[7]) for x in live]
        occ += [(r["id"], r["uri"], r["a"], r["began"], r["e"], r["to_end"]) for r in runs if id(r) not in joined]
        # found in history: every one of its faults read from history; it keeps its true end (cleared then)
        past = not live
        ended = max(r["e"] for r in runs) if past else now
        # said "found in history" when its faults were (whether it is on now is its own state word); never when a
        # live fault of it runs into none of them: that one is new
        said = (HISTORY if any(m[5] in history for m in members) else REPLAYED) if runs and all(
            joins.values()) else False
        try:
            with app.pool.connection() as conn:
                # this rule's finding on the unit; of a pack rule, whichever of its rows raised it (#396: deleted
                # and switched on again, it is the same rule and the same fault)
                got = conn.execute(f"SELECT {', '.join(COLS)} FROM findings WHERE subject = ? AND kind != 'manual' "
                                   "AND (rule_id = ? OR (pack_rule IS NOT NULL AND pack_rule = ?)) "
                                   "ORDER BY rule_id = ? DESC, id LIMIT 1",
                                   (subject, rule_id, rule.get("pack_rule"), rule_id)).fetchone()
            if got:
                f = _adopt(app, _row(got), rule_id, now)
                known = _known(app, f["id"], [m[5] for m in members])
                occ = [o for o in occ if o[0] not in known]
                plan = _plan(_held(app, f["id"]) if occ else [], occ, f["fixed_at"], reach,
                             {m[5]: m[3] for m in live})
                occ, widen, folds, cont, first = plan
                moves = first is not None and first < f["first_seen"]
                if not occ and not widen and not folds and not moves:
                    continue
                recur_ev = snap = None
                # a fault that began after the fix recurs it (A2), a replayed one still open now too: it cleared
                # and came back. (A period found in history never does: _occurred.)
                if f["state"] in ("fixed", "verified") and any(
                        len(o) < 5 and o[0] not in cont and o[3] > (f["fixed_at"] or now) for o in occ):
                    # #470: the chart covers the fault that came back
                    back = [o for o in occ if len(o) < 5 and o[0] not in cont and o[3] > (f["fixed_at"] or now)]
                    recur_ev = evidence(app, f, "recurrence", now, period=_period_of(app, back, rule_id))
                if moves or widen or folds:  # its window grew: the evidence and cost over it, read before the write
                    held = _held(app, f["id"])
                    for w_id, w_a, w_e, _t in widen:  # as it will hold them: wider
                        for x in held:
                            if x[0] == w_id:
                                x[2] = min(x[2], w_a)
                                x[3] = max(x[3], w_e) if w_e else x[3]
                    snap = evidence(app, {**f, "first_seen": min(first, f["first_seen"])}, "history", now,
                                    period=_period_of(app, occ, rule_id, held))
                with app.pool.connection() as conn, conn.transaction():
                    what = _occurred(app, f["id"], SYSTEM, now, occ, conn, recur_ev, seen=ended, cont=cont,
                                     widen=widen, first=first, snap=snap, folds=folds)
                out["occurrences"] += len(occ) - len(cont) - len(folds)
                if what == "recurred":
                    out["recurred"] += 1
                    _tell_sender(app, f["id"], "recurred")
                continue
            site = ha.ref_to_uri(g["site"]) if g.get("site") else ""
            equip_rec = _records(app, [subject]).get(subject) if subject.startswith("urn:equip") else None
            cls = classify(app, rule, rule_id)
            _create(app, site=site, kind="data" if cls == "data" else "rule", rule_id=rule_id, subject=subject,
                    title=f"{g['equip_dis']}: {g['rule']}", equip_dis=g["equip_dis"],
                    location=location_of(app, equip_rec, g.get("site_dis") or ""), cls=cls,
                    first_seen=min(o[2] for o in occ), last_seen=ended,
                    occurring=any(m[3] is None for m in members), actor=SYSTEM, now=now,
                    action=action_for(rule.get("pack_rule"), equip_rec), flagged=sorted({m[1] for m in members}), occ=occ,
                    from_history=said)
            out["created"] += 1
        except sqlite3.IntegrityError:
            continue  # a person raised the same finding a moment ago: the next run adds these to it
        except Exception:  # one group failing never stops the rest; its alarms are read again
            log.exception("findings: %s on %s", rule_id, subject)
            out["failed"] += 1
            history_failed = history_failed or any(m[5] in history for m in members)  # read again next run
            replays_failed = replays_failed or any(m[5] in replay_ids for m in members)
            top = min(top, min(m[5] for m in members) - 1) if any(m[5] > seen for m in members) else top
    _not_reporting(app, rep, now, out)
    with app.pool.connection() as conn, conn.transaction():
        conn.execute("INSERT OR REPLACE INTO meta (k, v) VALUES ('findings_alarm_seen', ?)", (str(top),))
        if history and not history_failed:
            conn.execute("INSERT OR IGNORE INTO meta (k, v) VALUES ('findings_history_taken', ?)", (str(now),))
        if replays_due and not replays_failed:
            conn.execute("INSERT OR IGNORE INTO meta (k, v) VALUES ('findings_replays_taken', ?)", (str(now),))
        # occurring now: any of its faults still open (one statement, whatever the number of findings)
        conn.execute(
            "UPDATE findings SET occurring = n, updated_at = ? FROM (SELECT f.id AS fid, EXISTS (SELECT 1 FROM "
            "finding_occurrences o JOIN alarms a ON a.id = o.alarm_id WHERE o.finding_id = f.id AND a.cleared_at IS "
            "NULL AND o.ended IS NULL) AS n FROM findings f WHERE f.kind != 'manual' AND f.rule_id != ?) WHERE id = fid AND occurring != n",
            (now, NOT_REPORTING))
        conn.execute("UPDATE findings SET last_seen = ? WHERE occurring = 1 AND rule_id != ? AND last_seen < ?",
                     (now, NOT_REPORTING, now - 300))
    _snoozes(app, now)
    out["proposed"] = _check_fixed(app, rep, now)
    out["health"] = len(calc_quality.HEALTH)
    return out


def _held(app, fid: int) -> list[list]:
    """[alarm id, point, start, end, ended, ran to a replay's end, folded into] of each occurrence row a finding
    holds: one found in history, or closed when its rule was switched on again (_adopt), ends where it was stored
    (ended); a live one where its alarm cleared, or now while it is on. folded into: the row of the one fault it is
    part of (a live fault going on from a period found in history, or periods a wider one bridged), else None."""
    with app.pool.connection() as conn:
        return [list(r) for r in conn.execute(
            "SELECT o.alarm_id, o.point_uri, o.opened_at, coalesce(o.ended, al.cleared_at, CASE WHEN al.id IS NOT NULL "
            "THEN 1e18 END, o.opened_at), o.ended IS NOT NULL, o.to_end, o.folded_into FROM finding_occurrences o "
            "LEFT JOIN alarms al ON al.id = o.alarm_id WHERE o.finding_id = ?", (fid,))]


def _plan(held: list, occ: list, fixed_at: float | None, reach, ends: dict | None = None) -> tuple:
    """#396: what the faults read this minute do to the occurrences a finding holds, as one fault per point
    wherever periods touch (_touch), so the same stored history gives the same occurrences however the replays
    came (one, two, in any order, again). Each held fault is its row and the rows folded into it.
    A period found in history: none it touches, a new occurrence; else the earliest it touches is widened over
    it, and any other it also touches (a wider period bridging two) is folded into that one. A live fault: one
    that began after the fix is a new occurrence (a recurrence, A2); else one going on from a held fault that
    ended (found in history, or its rule's before that rule was switched on again) is folded into it, never
    counted; else new. Returns (rows to add, widen [(row, start, end, to_end)], folds [(row, into)], cont {row:
    into}, the earliest start read). ends: where each live fault read ended (None: on now)."""
    comps: dict = {}
    for aid, uri, a, e, ended, to_end, into in sorted(held, key=lambda h: h[6] is not None):
        c = comps.get(into if into is not None and into in comps else aid)
        if c is None:
            comps[aid] = {"id": aid, "uri": uri, "a": a, "e": e, "to_end": bool(to_end), "hist": bool(ended)}
            continue
        c["hist"] = c["hist"] or bool(ended)
        if e > c["e"]:
            c["e"], c["to_end"] = e, bool(to_end)
        c["a"] = min(c["a"], a)
    for c in comps.values():
        c["was"] = (c["a"], c["e"])
    add, folds, cont, firsts = [], [], {}, []

    def fold(hits):
        keep = min(hits, key=lambda c: (c["a"], c["id"]))
        for c in hits:
            if c is not keep:
                folds.append((c["id"], keep["id"]))
                del comps[c["id"]]
                keep["a"], keep["hist"] = min(keep["a"], c["a"]), keep["hist"] or c["hist"]
                if c["e"] > keep["e"]:
                    keep["e"], keep["to_end"] = c["e"], c["to_end"]
        return keep
    for o in sorted(occ, key=lambda o: (len(o) < 5, o[2])):  # the periods found in history first
        firsts.append(o[2])
        if len(o) > 4:
            hits = [c for c in comps.values() if _touch(o[1], o[2], o[4], o[5], c, reach)]
            if not hits:
                add.append(o)
                continue
            keep = fold(hits)
            keep["a"] = min(keep["a"], o[2])
            if o[4] > keep["e"]:
                keep["e"], keep["to_end"] = o[4], bool(o[5])
            continue
        add.append(o)
        if fixed_at and o[3] > fixed_at:
            continue
        e = (ends or {}).get(o[0])
        hits = [c for c in comps.values() if c["hist"] and _touch(o[1], o[2], 1e18 if e is None else e, False, c,
                                                                     reach)]
        if hits:
            cont[o[0]] = fold(hits)["id"]
    widen = [(c["id"], c["a"], c["e"], c["to_end"]) for c in comps.values() if "was" in c and (c["a"], c["e"]) !=
             c["was"] and c["e"] < 1e17] + [(c["id"], c["a"], 0.0, False) for c in comps.values() if "was" in c and
                                            c["e"] >= 1e17 and c["a"] < c["was"][0]]
    return add, widen, folds, cont, min(firsts, default=None)



def _runs(hist: list) -> list[dict]:
    """#396: periods found in history (alarm rows), one run per point where they touch (TOUCH_S, a replay's step):
    the same fault, whether they came in one replay or in two. A run is its earliest period's row, from the first
    start to the last end; to_end: it was still on where its replay stopped (alarms.REPLAY_END)."""
    from baler.single import alarms

    out: list[dict] = []
    for m in sorted(hist, key=lambda m: (m[1], m[2])):
        r = out[-1] if out else None
        if r and r["uri"] == m[1] and m[2] <= r["e"] + TOUCH_S:
            if m[3] >= r["e"]:
                r["e"], r["to_end"] = m[3], m[8] == alarms.REPLAY_END
            continue
        out.append({"id": m[5], "uri": m[1], "a": m[2], "e": m[3], "began": m[7], "to_end": m[8] == alarms.REPLAY_END})
    return out


def _reach(app, rule_id: str, e: float, to_end: bool, cache: dict, site: str = "") -> float:
    """Where a fault that ended at `e` still touches the next one: TOUCH_S after. One still on where its replay
    stopped (alarms.REPLAY_END: only a replay up to the present) reaches TOUCH_S past when that switch-on finished
    (replay_runs; never past the replay's end and the time it took: a switch-on that
    took 20 minutes is no gap in the fault), and no further: a server stopped, or the rule switched off, between
    the replay and the next live run is a gap, and the fault after it a new one."""
    if not to_end:
        return e + TOUCH_S
    if (rule_id, e, site) not in cache:  # the replay over its site (a catch-up), else over every site
        with app.pool.connection() as conn:
            done = conn.execute("SELECT done, took FROM replay_runs WHERE rule_id = ? AND end BETWEEN ? AND ? AND site "
                                "IN (?, '') ORDER BY site = ? DESC, end DESC LIMIT 1",
                                (rule_id, e - 1, e + 1, site, site)).fetchone()
        # and never past its end and the time the replay took: a wrong or stale record glues nothing
        cache[(rule_id, e, site)] = min(max(done[0], e), e + (done[1] or 0)) + TOUCH_S if done else e + TOUCH_S
    return cache[(rule_id, e, site)]


def _touch(uri: str, a: float, e: float, to_end: bool, r: dict, reach) -> bool:
    """Whether a fault on `uri` from a to e and run r (a period, or one held) are one fault: the same point,
    overlapping or within TOUCH_S of each other (_reach)."""
    return uri == r["uri"] and a <= reach(r["e"], r["to_end"], uri) and r["a"] <= reach(e, to_end, uri)


def _adopt(app, f: dict, rule_id: str, now: float) -> dict:
    """#396, H1: a finding follows its pack rule. Its rule deleted and that pack rule switched on again (another
    row, another id): the finding is the new rule's from now, judged by it, and says so. The deleted rule's alarm
    still open can never clear (nothing judges it): the occurrence it is ends here, and the new rule's live fault
    that goes on from it is the same occurrence (sync: cont), never a second."""
    if f["rule_id"] == rule_id:
        return f
    with app.pool.connection() as conn, conn.transaction():
        ok = conn.execute("SELECT (SELECT 1 FROM rules WHERE id = f.rule_id) IS NULL AND (SELECT pack_rule FROM rules "
                          "WHERE id = ?) = f.pack_rule FROM findings f WHERE f.id = ? AND f.rule_id = ?",
                          (rule_id, f["id"], f["rule_id"])).fetchone()
        if not (ok and ok[0]):
            return f
        closed = conn.execute(
            "UPDATE finding_occurrences SET ended = ? WHERE finding_id = ? AND ended IS NULL AND alarm_id IN (SELECT "
            "id FROM alarms WHERE rule_id = ? AND cleared_at IS NULL)", (now, f["id"], f["rule_id"])).rowcount
        conn.execute("UPDATE findings SET rule_id = ?, updated_at = ? WHERE id = ?", (rule_id, now, f["id"]))
        event(conn, f["id"], SYSTEM, "rule", f["state"], f["state"],
              note="its rule was switched on again: judged by the rule now on"
                   + (f"; the deleted rule's fault still open ends here ({closed} point"
                      f"{'' if closed == 1 else 's'})" if closed else ""),
              detail={"from_rule": f["rule_id"], "to_rule": rule_id, "closed": closed}, now=now)
    return {**f, "rule_id": rule_id}


def _known(app, fid: int, alarm_ids: list[int]) -> set[int]:
    if not alarm_ids:
        return set()
    with app.pool.connection() as conn:
        return {a for (a,) in conn.execute(f"SELECT alarm_id FROM finding_occurrences WHERE finding_id = ? AND alarm_id "
                                           f"IN ({','.join('?' * len(alarm_ids))})", (fid, *alarm_ids))}


def _not_reporting(app, rep: dict, now: float, out: dict) -> None:
    """A6: one data finding per site and connection while any of its points is not reporting. A point that has
    never reported is not "stopped" (the morning view lists it as not judged)."""
    groups: dict[tuple, list[str]] = {}
    for u, last in rep["stale"].items():
        if last is None:
            continue
        _e, site = rep["map"].get(u, (None, None))
        groups.setdefault((site or "", connector_of(u)), []).append(u)
    with app.pool.connection() as conn:
        existing = {r[0]: _row(r[1:]) for r in conn.execute(
            f"SELECT subject, {', '.join(COLS)} FROM findings WHERE rule_id = ?", (NOT_REPORTING,)).fetchall()}
    live = set()
    for (site, conn_key), pts in groups.items():
        subject = f"conn:{site}:{conn_key}"
        live.add(subject)
        name = connection_title(app, site, conn_key, pts)
        f = existing.get(subject)
        try:
            if f is None:
                sites = _records(app, [site]) if site else {}
                _create(app, site=site, kind="data", rule_id=NOT_REPORTING, subject=subject,
                        title=f"Not reporting: {name}", equip_dis=name, location=_dis(sites.get(site)),
                        cls="data", first_seen=min((rep["last"].get(u) or now) for u in pts), last_seen=now,
                        occurring=True, actor=SYSTEM, now=now, flagged=sorted(pts)[:MAX_POINTS * 3],
                        occ=[(_quiet_id(u), u, rep["last"].get(u) or now) for u in pts],
                        action="Check the connection to the devices listed: network, power, and the source's "
                               "own status page; then check each device answers.")
                out["created"] += 1
                continue
            recur_ev = evidence(app, f, "recurrence", now) if (not f["occurring"] and f["state"] in ("fixed", "verified")) \
                else None
            recurred = False
            with app.pool.connection() as conn, conn.transaction():
                cur = _row(conn.execute(f"SELECT {', '.join(COLS)} FROM findings WHERE id = ?", (f["id"],)).fetchone())
                if not cur["occurring"]:  # it stopped again: an occurrence, and a recurrence after a fix
                    if cur["state"] in ("fixed", "verified"):
                        conn.execute("UPDATE findings SET state = 'recurred', recurrences = recurrences + 1, occurrences = "
                                     "occurrences + 1, occurring = 1, last_seen = ?, check_state = NULL, updated_at = ? "
                                     "WHERE id = ?", (now, now, f["id"]))
                        ev = event(conn, f["id"], SYSTEM, "recurred", cur["state"], "recurred",
                                   note="stopped reporting again",
                                   detail={"reversal_at": min((rep["last"].get(u) or now) for u in pts),
                                           **({"evidence": recur_ev[1]} if recur_ev else {})}, now=now)
                        if recur_ev:
                            _store(conn, f["id"], "recurrence", now, "Baler", *recur_ev, ev)
                        recurred = True
                    elif cur["state"] == "wontfix":
                        conn.execute("UPDATE findings SET silent = silent + 1, occurring = 1, last_seen = ? WHERE id = ?",
                                     (now, f["id"]))
                    else:
                        conn.execute("UPDATE findings SET occurrences = occurrences + 1, occurring = 1, last_seen = ?, "
                                     "updated_at = ? WHERE id = ?", (now, now, f["id"]))
                elif cur["last_seen"] < now - 300:
                    conn.execute("UPDATE findings SET last_seen = ? WHERE id = ?", (now, f["id"]))
                for u in pts:
                    conn.execute("INSERT OR IGNORE INTO finding_occurrences (finding_id, alarm_id, point_uri, opened_at, "
                                 "seen_at) VALUES (?, ?, ?, ?, ?)", (f["id"], _quiet_id(u), u, rep["last"].get(u) or now,
                                                                     now))
            if recurred:
                out["recurred"] += 1
                _tell_sender(app, f["id"], "recurred")
        except Exception:  # one connection failing never stops the rest
            log.exception("findings: not reporting %s", subject)
            out["failed"] += 1
    with app.pool.connection() as conn:
        for subject, f in existing.items():
            if subject not in live and f["occurring"]:
                conn.execute("UPDATE findings SET occurring = 0, updated_at = ? WHERE id = ?", (now, f["id"]))
    _rename_connections(app, existing, groups)


def _rename_connections(app, existing: dict, groups: dict) -> None:
    """#398: a data item stored under a name made of an internal id ("computed points 53") takes connection_title's
    name, once, at the next sync; open or closed. Its points: the ones not reporting now, else those it holds."""
    held: dict[int, list[str]] = {}
    with app.pool.connection() as conn:
        for fid, u in conn.execute("SELECT o.finding_id, o.point_uri FROM finding_occurrences o JOIN findings f ON "
                                   "f.id = o.finding_id WHERE f.rule_id = ?", (NOT_REPORTING,)):
            held.setdefault(fid, []).append(u)
    named = {}
    for subject, f in existing.items():
        key = subject.removeprefix(f"conn:{f['site']}:")
        if key != subject:
            named[subject] = (key, connection_title(app, f["site"], key, groups.get((f["site"], key)) or
                                                    held.get(f["id"], [])))
    # two open items of one site that would read the same: each says what sets it apart, in words
    seen: dict[tuple, int] = {}
    for subject, (_k, name) in named.items():
        if existing[subject]["state"] not in CLOSED:
            seen[(existing[subject]["site"], name)] = seen.get((existing[subject]["site"], name), 0) + 1
    for subject, (key, name) in named.items():
        f = existing[subject]
        if f["state"] not in CLOSED and seen[(f["site"], name)] > 1:
            name = f"{name} ({_made_by(app, key)})"
        title = f"Not reporting: {name}"[:300]  # as stored: a longer name must not read as renamed at every sync
        if f["title"] != title:
            with app.pool.connection() as conn, conn.transaction():
                conn.execute("UPDATE findings SET title = ?, equip_dis = ? WHERE id = ?",
                             (title, name, f["id"]))
                # #629: the history says the data item's name changed, and from what (its state is untouched)
                event(conn, f["id"], SYSTEM, "renamed", f["state"], f["state"],
                      note=f'the data item is now called "{name}" (it was "{f["title"].removeprefix("Not reporting: ")}")')


def _made_by(app, key: str) -> str:
    """#398: what makes a data item's points, in words, to tell two of the same name apart: a calculation by its own
    name (or that it was deleted, or is gone), a script's or a derivation's output; never an id."""
    kind, _, name = key.partition("/")
    if kind == "calc" and name.isdigit():
        with app.pool.connection() as conn:
            row = conn.execute("SELECT name FROM calcs WHERE id = ?", (int(name),)).fetchone()
            gone = None if row else conn.execute("SELECT name FROM calc_trash WHERE id = ?", (int(name),)).fetchone()
        return (f"calculation {row[0]}" if row else f"calculation {gone[0]}, deleted" if gone
                else "its calculation is gone")
    return {"derived": "a script's output", "computed": "a derivation's output"}.get(kind) or connector_name(key)


def _quiet_id(uri: str) -> int:
    """A not-reporting occurrence's stand-in for an alarm id: negative, stable per point."""
    return -int(hashlib.sha256(uri.encode()).hexdigest()[:12], 16)


def _snoozes(app, now: float) -> None:
    """A snooze that has run out ends on its own, in the history (A9)."""
    with app.pool.connection() as conn, conn.transaction():
        for fid, state, until in conn.execute("SELECT id, state, snooze_until FROM findings WHERE snooze_until IS NOT "
                                              "NULL AND snooze_until <= ?", (now,)).fetchall():
            conn.execute("UPDATE findings SET snooze_until = NULL, updated_at = ? WHERE id = ?", (now, fid))
            event(conn, fid, SYSTEM, "snooze ended", state, state, note="its date came", now=until)


# ------------------------------------------------------------------ A4 and A5: is a fixed fault staying clear?

def _daytype(ts: float, tz: str) -> str:
    return "weekend" if datetime.fromtimestamp(ts, ZoneInfo(tz)).weekday() >= 5 else "weekday"


CHECK_EVERY = 3600  # a fixed finding's clear period is looked at once an hour, not every minute


def _silences(t, after: float, quiet: float) -> list[tuple]:
    """THE gap detector, shared by clear_check and judgeable(): in one point's reading times t (seconds, ascending,
    read from `after - quiet`), every silence longer than quiet that ends after `after`, as (last reading, next
    reading); (None, first reading) when the first comes after `after`. A silence that long made the finding not
    judgeable (no reading for not_reporting_minutes); a shorter dropout is the coverage rule's."""
    out = []
    if len(t) and t[0] > after:
        out.append((None, float(t[0])))
    for a, b in zip(t[:-1].tolist(), t[1:].tolist()):
        if b - a > quiet and b > after:
            out.append((a, b))
    return out


def rule_gaps(app, f: dict, a: float, b: float) -> list[dict]:
    """The times in [a, b] a rule finding's own rule did not judge its unit (unit_health.unjudged: its run history),
    each {"start", "end", "code", "words"}, latest last; [] for a finding no rule judges."""
    from baler.single import unit_health

    if f.get("kind") != "rule" or not f.get("rule_id") or f["rule_id"] == NOT_REPORTING:
        return []
    name = (all_rules(app).get(f["rule_id"]) or {}).get("name")
    return unit_health.unjudged(app, f["rule_id"], unit_health._unit_uris(app, f["subject"]), a, b, name,
                                site_tz(app, f["site"] or None))


def _refusal_code(cs: dict) -> str | None:
    """The REASONS code a verify refused for not being judged carries: not judged now (its own), or waiting after the
    clock restarted on time its rule did not judge (the restart's code); None for a refusal that is not about it."""
    if cs.get("status") == "not_judged":
        return cs.get("code")
    if cs.get("status") != "ready":
        return (cs.get("restarted") or {}).get("code")
    return None


def restarted_words(r: dict, data: str = "its data stopped") -> str:
    """Why the clear-period clock restarted, in words: its rule did not judge it (and why), or its data stopped."""
    if r.get("why"):
        return f"its rule did not judge it {r['since_local']} to {r['until_local']} ({r['why']})"
    return f"{data} {r['since_local']} to {r['until_local']}"


def _on_after_fix(app, f: dict) -> tuple | None:
    """#396: (seconds, until, words) a period found in stored history shows the fault still on after the finding was
    marked fixed, or None. An old event: it never reopens the finding nor notifies, but the finding says so and the
    clear-period clock runs only from its end."""
    if not f.get("fixed_at") or f["kind"] == "manual":
        return None
    with app.pool.connection() as conn:
        late = conn.execute("SELECT max(o.ended) FROM finding_occurrences o WHERE o.finding_id = ? AND o.ended > ? "
                            "AND NOT EXISTS (SELECT 1 FROM alarms a WHERE a.id = o.alarm_id AND a.backfilled = 0)",
                            (f["id"], f["fixed_at"])).fetchone()[0]
    if late is None:
        return None
    secs = late - f["fixed_at"]
    return secs, late, f"still on for {_span_words(secs)} after it was marked fixed, found in past readings"


def _span_words(secs: float) -> str:
    m = max(1, round(secs / 60))
    if m < 120:
        return f"{m} minute{'' if m == 1 else 's'}"
    h = round(m / 60, 1)
    if h < 48:
        return f"{h:g} hours"
    return f"{round(h / 24, 1):g} days"


def clear_check(app, f: dict, rep: dict, now: float, known: list[tuple] = (), seen: tuple | None = None) -> dict:
    """Where a fixed finding stands: waiting (n of N days clear), not judged since (A5), conditions not seen, the
    fault still on, or ready (propose verified). A day the fault was on is never a clear day. Never changes the
    state itself."""
    cfg = rule_settings(app, f["rule_id"])
    tz = site_tz(app, f["site"] or None)
    since = f["fixed_at"] or now
    base0 = {"days_clear": 0, "of": cfg["clear_days"], "checked_at": now}
    # #396: stored history found after the fix was reported that shows the fault still on after it: never a clear
    # day, and the clock runs only from where that period ended (its alarm rows can be replaced by a later replay:
    # the occurrence keeps its end). Said whatever else the check says
    late = _on_after_fix(app, f)
    if late:
        base0["history_after_fix"] = {"until": late[1], "until_local": local(late[1], tz), "words": late[2]}
    if f["kind"] == "manual":
        return {**base0, "status": "manual", "rule": "no rule checks a finding raised by hand: a person confirms it "
                                                    "after looking at the equipment"}
    pts = _snap_points(app, f["id"])
    j = judgeable(app, f, now, checking=True)
    if not j.ok and not j.restarts and not j.on:  # A5: the clock is stopped, never advanced, while it can't be judged
        return {**base0, "status": "not_judged", "since": j.since, "since_local": j.since_local, "code": j.code,
                "reason": f"{j.reason}: the clear-period clock is stopped"}
    if f["rule_id"] and f["rule_id"] != NOT_REPORTING:
        # backfilled ones too: a fault judged later over a gap still means the fix didn't hold
        faults_since = _alarm_rows(app, f["rule_id"], pts, since, now)
    else:
        faults_since = []
    if f["occurring"] or any(r[3] is None for r in faults_since):
        return {**base0, "status": "still_on", "reason": "the fault is still on since the fix was reported"}
    if late:
        faults_since = [*faults_since, (None, None, since, late[1])]
    fault_days = set()
    for _r, _p, o, c, *_x in faults_since:
        d = datetime.fromtimestamp(max(o, since), ZoneInfo(tz)).date()
        end = datetime.fromtimestamp(min(c, now), ZoneInfo(tz)).date()
        while d <= end:
            fault_days.add(d.isoformat())
            d += timedelta(days=1)
    import numpy as np

    from baler.single import history

    per_day: dict[str, float] = {}
    quiet = settings(app)["not_reporting_minutes"] * 60
    # (last reading, next reading): times the finding could not be judged since the fix, from its readings and from
    # what the checker saw (known: a stored "not judged", and the restart already recorded, so a gap later back-filled
    # still restarted the clock)
    stopped: list[tuple] = [(a, b) for a, b in known if b and b > since]
    back: list[float] = []  # seen = (since, when the checker saw it not judged): each point's first reading after
    with app.pool.connection() as conn:
        for i, u in enumerate(pts):
            ts, _v = history.read_arrays(conn, u, int((since - quiet) * 1000), int(now * 1000))
            if len(ts) == 0:
                continue  # no reading at all: judgeable() said so above
            t = ts / 1000.0
            stopped += _silences(t, since, quiet)
            if seen:
                later = t[t > seen[1]]
                if len(later):
                    back.append(float(later[0]))
            t = t[t >= since]
            if i >= MAX_POINTS or len(t) < 2:
                continue
            d = np.diff(t)
            med = float(np.median(d))
            g = max(3 * med, 600.0)
            for x, dx in zip(t[:-1].tolist(), d.tolist()):
                day = datetime.fromtimestamp(x, ZoneInfo(tz)).date().isoformat()
                per_day[day] = per_day.get(day, 0.0) + (dx if dx <= g else med) / max(1, min(len(pts), MAX_POINTS))
    if seen:  # the checker saw it not judged: the clock restarts from when its data actually came back
        stopped.append((seen[0], max(back) if back else now))
    with app.pool.connection() as conn:
        occ = [o for (o,) in conn.execute("SELECT opened_at FROM finding_occurrences WHERE finding_id = ?", (f["id"],))]
    need = {_daytype(o, tz) for o in occ} or {"weekday"}
    good = sorted(d for d, secs in per_day.items() if secs / 86400 >= cfg["clear_coverage"] and d not in fault_days)
    # the day the fix was reported and today are partial: whole days only
    first_day = datetime.fromtimestamp(since, ZoneInfo(tz)).date().isoformat()
    restarted = None
    if stopped:
        # A5, settled: a time the finding could not be judged RESTARTS the clock (consecutive observed clear days),
        # from the day its data came back; it never resumes. Shorter dropouts stay under the coverage rule.
        a, b = max(stopped, key=lambda x: x[1])
        restarted = {"since": a, "until": b, "since_local": local(a, tz) if a else "before the fix was reported",
                     "until_local": local(b, tz)}
        first_day = max(first_day, datetime.fromtimestamp(b, ZoneInfo(tz)).date().isoformat())
    # #403: a day is a clear day only if the finding's rule ran and judged it that day (its run history: no failure,
    # no gap longer than a run's window, no span that could not check its points). Time it did not judge restarts
    # the clock, as data that stopped does: the clear days are consecutive days the rule judged clear
    gaps = rule_gaps(app, f, since, now)
    if gaps and (not restarted or gaps[-1]["end"] >= restarted["until"]):
        g = gaps[-1]
        restarted = {"since": g["start"], "until": g["end"], "since_local": local(g["start"], tz),
                     "until_local": local(g["end"], tz), "code": g["code"], "why": g["words"]}
        first_day = max(first_day, datetime.fromtimestamp(g["end"], ZoneInfo(tz)).date().isoformat())
    if late:
        first_day = max(first_day, datetime.fromtimestamp(late[1], ZoneInfo(tz)).date().isoformat())
    today = datetime.fromtimestamp(now, ZoneInfo(tz)).date().isoformat()
    good = [d for d in good if first_day < d < today]
    seen = {("weekend" if datetime.fromisoformat(d).weekday() >= 5 else "weekday") for d in good}
    total = sum(per_day.values()) / max(now - since, 1)
    base = {**base0, "days_clear": len(good), "coverage": round(min(total, 1.0), 3),
            "fault_days": len(fault_days), "day_types_needed": sorted(need), "day_types_seen": sorted(seen),
            "rule": f"{cfg['clear_days']} days clear with {cfg['clear_coverage']:.0%} coverage, on the day types the "
                    f"fault happened on ({cfg['source']}; ours, not from a standard)"}
    if restarted:
        base["restarted"] = restarted
    if len(good) >= cfg["clear_days"]:
        if need <= seen:  # _judged: the verdict it passed, for the proposal's event (popped before it is stored)
            return {**base, "status": "ready", "_judged": {"ok": j.ok, "reason": j.reason or "every point present "
                                                                                    "and reporting"}}
        return {**base, "status": "conditions_not_seen",
                "reason": "conditions not seen since the fix: no clear " + " or ".join(sorted(need - seen)) + " yet"}
    if restarted:
        return {**base, "status": "waiting",
                "reason": f"clear-period clock restarted: {restarted_words(restarted)}; {len(good)} of "
                          f"{cfg['clear_days']} days clear since"}
    return {**base, "status": "waiting"}


def rule_delay(rule: dict | None) -> tuple[int | None, str]:
    """#530: (minutes, what they are) a rule needs after a repair before it can answer: its own delay, the longest
    held(cond, minutes) in its code, read from its syntax tree as alarms.holds_past reads it (a held() in a comment
    or a string is not one; held(x, 30.0) and held(x, minutes=30) are), else its look-back (the readings it reads at
    once). (None, "") when it records neither."""
    import ast

    mins = []
    try:
        tree = ast.parse((rule or {}).get("code") or "")
    except SyntaxError:
        tree = None
    for n in ast.walk(tree) if tree else ():
        if isinstance(n, ast.Call) and getattr(n.func, "id", None) == "held":
            m = n.args[1] if len(n.args) >= 2 else next((k.value for k in n.keywords if k.arg == "minutes"), None)
            if isinstance(m, ast.Constant) and isinstance(m.value, (int, float)) and not isinstance(m.value, bool) \
                    and math.isfinite(m.value) and m.value > 0:
                mins.append(math.ceil(m.value))
    if mins:
        return max(mins), "this rule's own delay"
    lb = (rule or {}).get("lookback_min") or ((rule or {}).get("definition") or {}).get("lookback_min")
    return (int(lb), "this rule's look-back: the readings it judges at once") if lb else (None, "")


def after_repair(app, f: dict, now: float) -> dict | None:
    """#530: what a fixed finding's repair link says of the check after the repair was reported: how long the unit
    must run before its rule can answer (rule_delay), when its rule last checked (its run history, unit_health)
    and whether that answer is in yet, and the long confirmation's length and where that comes from (the
    clear period, rule_settings). None for one no rule checks (raised by hand) and for Not reporting (its data
    coming back is its answer)."""
    if f.get("kind") == "manual" or not f.get("rule_id") or f["rule_id"] == NOT_REPORTING:
        return None
    from baler.single import unit_health

    live = all_rules(app).get(f["rule_id"])
    frozen_rule = None
    if live is None:  # its rule was removed since: the delay as frozen with its evidence, and no check will answer
        snaps = snapshots(app, f["id"], with_series=False) if f.get("id") else []
        frozen_rule = (snaps[0].get("rule") if snaps else None) or {}
    mins, what = rule_delay(live if live is not None else frozen_rule)
    span = unit_health._span_now(app, [f["rule_id"]], now).get(f["rule_id"])  # its latest span of runs
    last = min(span[1], now) if span and span[1] else None
    tz = site_tz(app, f["site"] or None)
    fixed = f.get("fixed_at") or now
    cfg = rule_settings(app, f["rule_id"])
    cs = f.get("check_state") or {}
    start = fixed + (mins or 0) * 60
    return {"removed": live is None, "minutes": mins, "minutes_are": what, "answer_from": start, "answer_from_local": local(start, tz),
            "last_check": last, "last_check_local": local(last, tz), "answered": bool(last and last >= start),
            "clear_days": cfg["clear_days"], "days_clear": cs.get("days_clear", 0),
            "confirm_words": f"{cfg['clear_days']} days clear with {cfg['clear_coverage']:.0%} coverage, on the day "
                             f"types the fault happened on: {cfg['source']} (Baler's own, not from a standard)"}


def _check_fixed(app, rep: dict, now: float) -> int:
    """The clear-period clock, once an hour per fixed finding. It consults judgeable() (through clear_check): while
    the finding can't be judged the stored clock is stopped at 0 (a "ready" already proposed is withdrawn), and
    "ready" is never stored. When the data comes back the clock restarts, in the history. A change in the model is
    looked at on every tick, not hourly: a fixed finding one of whose points left the model (or came back) is checked
    at once, so a point out of the model between two hourly checks is still seen (a removal and re-add inside one
    tick, a minute, is not)."""
    proposed = 0
    with app.pool.connection() as conn:
        moved = sorted({fid for fid, u, g in conn.execute(
            "SELECT f.id, o.point_uri, json_extract(f.check_state, '$.gone') FROM findings f JOIN finding_occurrences o "
            "ON o.finding_id = f.id WHERE f.state = 'fixed' AND coalesce(json_extract(f.check_state, '$.status'), '') "
            "!= 'manual'") if (u not in rep["map"]) != (u in json.loads(g or "{}"))})
        rows = conn.execute(f"SELECT {', '.join(COLS)} FROM findings WHERE state = 'fixed' AND coalesce(json_extract("
                            "check_state, '$.status'), '') != 'manual' AND (coalesce(json_extract("
                            "check_state, '$.checked_at'), 0) <= ? OR id IN (SELECT value FROM json_each(?)))",
                            (now - CHECK_EVERY, json.dumps(moved))).fetchall()
    for r in rows:
        f = _row(r)
        old = f["check_state"] or {}
        was = old.get("status")
        try:
            known = []
            if old.get("restarted"):
                known.append((old["restarted"].get("since"), old["restarted"].get("until")))
            # judgeable() said no at the last check: the clock restarts from when the data came back
            seen = None
            if was == "not_judged":  # since: the last reading, else when the check saw it (a point gone, say)
                at = old.get("checked_at") or now
                seen = (old.get("since") or at, at)
            # a point out of the model: when a check first saw it gone; back at the first check that sees it in the
            # model again. Its readings may never have stopped: the restart is from that check, never earlier.
            was_gone = old.get("gone") or {}
            gone = {u: was_gone.get(u, now) for u in _snap_points(app, f["id"]) if u not in rep["map"]}
            back = [(at, now) for u, at in was_gone.items() if u not in gone]
            known += back
            st = clear_check(app, f, rep, now, known, seen)
            if gone:
                st["gone"] = gone
            if back and (st.get("restarted") or {}).get("until", 0) < now:
                # back in the model while still on or not judged for another reason: the restart is kept all the same
                a = min(x[0] for x in back)
                st["restarted"] = {"since": a, "until": now, "since_local": local(a, site_tz(app, f["site"] or None)),
                                   "until_local": local(now, site_tz(app, f["site"] or None))}
            if old.get("restarted") and not st.get("restarted"):
                st["restarted"] = old["restarted"]  # kept through "still on" and "not judged": one line per gap
            if was == "ready" and st["status"] == "ready":
                # still ready: the proposal and its snapshot stand; looked at again in an hour
                with app.pool.connection() as conn:
                    conn.execute("UPDATE findings SET check_state = json_set(check_state, '$.checked_at', ?) WHERE id = "
                                 "? AND state = 'fixed' AND fixed_at = ?", (now, f["id"], f["fixed_at"]))
                continue
            snap = evidence(app, f, "verification", now, window=(f["fixed_at"], now)) if st["status"] == "ready" \
                else None
        except Exception:  # one finding failing never stops the others
            log.exception("findings: clear check on %s", f["id"])
            continue
        judged = st.pop("_judged", None)  # the judgeable() verdict a "ready" passed: stamped on its event
        try:
            with app.pool.connection() as conn, conn.transaction():
                r2 = st.get("restarted")
                restart = bool(r2 and (old.get("restarted") or {}).get("until") != r2["until"])
                if restart:  # one history line per gap: this one, not a "check" repeating it
                    event(conn, f["id"], SYSTEM, "clock restarted", "fixed", "fixed",
                          note=f"clear-period clock restarted: {restarted_words(r2, 'data stopped')}", detail=r2,
                          now=now)
                if snap:  # the proposal's event first, stamped; then its snapshot, linked to it (snapshots())
                    ev = event(conn, f["id"], SYSTEM, "verified proposed", "fixed", "fixed",
                               note=f"clear {st['days_clear']} days with {st['coverage']:.0%} coverage: confirm to "
                                    "close", detail={"evidence": snap[1], "judgeable": judged}, now=now)
                    st["snapshot"] = _store(conn, f["id"], "verification", now, "Baler", *snap, ev)
                    st["at"] = now
                # only while it is still the same fix: a person may have acted since it was read
                if not conn.execute("UPDATE findings SET check_state = ?, updated_at = ? WHERE id = ? AND state = "
                                    "'fixed' AND fixed_at = ?", (_j(st), now, f["id"], f["fixed_at"])).rowcount:
                    raise _Changed
                if st["status"] != "ready" and st["status"] != was and not restart:
                    # the restart has its own line; a later change of status doesn't say it again
                    note = (f"{st['days_clear']} of {st['of']} days clear since its data came back "
                            f"{r2['until_local']}" if r2 and st["status"] == "waiting" else
                            st.get("reason") or f"{st['days_clear']} of {st['of']} days clear")
                    event(conn, f["id"], SYSTEM, "check", "fixed", "fixed", note=note, now=now)
        except _Changed:
            continue
        if st["status"] == "ready":
            proposed += 1
    return proposed


class _Changed(Exception):
    """The finding changed under a system update: roll it back, leave the person's change."""


# ------------------------------------------------------------------ what people do

def _tell_sender(app, fid: int, what: str) -> None:
    """H9: the person who sent the finding hears once when it is confirmed or recurs (findings_handoff)."""
    try:
        from baler.single import findings_handoff
    except ImportError:
        return
    findings_handoff.tell_sender(app, fid, what)


def _when(v, what: str, tz: str = "UTC", end_of_day: bool = False) -> float:
    """A time from the API: epoch s or ms, an ISO time, or a date (YYYY-MM-DD) in the site's zone: its start, or
    with end_of_day its last second (a due date is due by the end of that day)."""
    from baler.single.calcs import _when as when_ms

    bad = FindingError(f"{what} is a date (YYYY-MM-DD) or an ISO time between 1970 and 2200")
    if isinstance(v, bool):
        raise bad
    if isinstance(v, (int, float)):
        out = float(v) / 1000 if v > 1e11 else float(v)
    elif isinstance(v, str) and len(v) == 10:
        try:
            d = datetime.fromisoformat(v).replace(tzinfo=ZoneInfo(tz))
        except ValueError:
            raise bad from None
        out = (d + timedelta(days=1)).timestamp() - 1 if end_of_day else d.timestamp()
    elif isinstance(v, str) and len(v) <= 40:
        try:
            ms = when_ms(v)  # epoch milliseconds, or None
        except Exception:  # noqa: BLE001
            ms = None
        if ms is None:
            raise bad
        out = float(ms) / 1000
    else:
        raise bad
    if not math.isfinite(out) or not 0 <= out <= TIME_MAX:
        raise bad
    return out


TIME_MAX = 7258118400.0  # 2200-01-01


def _money(req: dict, key: str) -> float | None:
    v = req.get(key)
    if v is None or v == "":
        return None
    if isinstance(v, bool) or not isinstance(v, (int, float)) or not math.isfinite(v) or abs(v) > 1e12:
        raise FindingError(f"{key} is a number")
    return float(v)


def _text(req: dict, key: str, limit: int = 2000, required: bool = False, label: str | None = None) -> str | None:
    """`label`: what the form calls the field, said in a refusal instead of its key (#484)."""
    v = req.get(key)
    if v is None or (isinstance(v, str) and not v.strip()):
        if required:
            raise FindingError(f"{label or key} is required")
        return None
    if not isinstance(v, str):
        raise FindingError(f"{label or key} must be text")
    return v.strip()[:limit]


def _duplicated(app, f: dict, v, sc=None) -> dict:
    """#406: the finding a won't-fix "duplicate" names: its number at the same site ("F-12" or 12), not itself,
    and one the caller may see (`sc`: their scope; None, a caller inside Baler)."""
    v = v.strip() if isinstance(v, str) else v  # " f-1 ", "F-1" and "1" all name F-1
    n = v[2:] if isinstance(v, str) and v.upper().startswith("F-") else v
    try:
        n = int(str(n).strip()) if n is not None and not isinstance(n, bool) and str(n).strip() else None
    except ValueError:
        n = None
    if n is None:
        raise FindingError("Duplicate of is required: the number of the finding it duplicates, like F-12")
    with app.pool.connection() as conn:
        r = conn.execute(f"SELECT {', '.join(COLS)} FROM findings WHERE site = ? AND number = ?", (f["site"], n)).fetchone()
    other = _row(r) if r else None
    if other is None or (sc is not None and not visible(sc, other)):
        raise FindingError(f"Duplicate of: there is no finding F-{n} at this site", 404)
    if other["id"] == f["id"]:
        raise FindingError("Duplicate of names another finding, not this one")
    if other["state"] in CLOSED:  # #626: never a closed one, so never a loop (A of B, B of A)
        raise FindingError(f"Duplicate of: F-{n} is {WORDS[other['state']].lower()}; name a finding that is not closed")
    return other


def act(app, fid: int, action: str, req: dict, actor: dict, now: float | None = None, sc=None,
        note_max: int = 2000) -> dict:
    """A person's step on a finding. Raises FindingError (409 for a step the state doesn't allow). `sc`: the caller's
    scope, for a step that names another finding (won't fix: duplicate). `note_max`: the note's length kept (a note
    Baler writes around someone's full text is longer, #636)."""
    now = now or time.time()
    f = load(app, fid)
    if f is None:
        raise FindingError("no such finding", 404)
    st = f["state"]
    tz = site_tz(app, f["site"] or None)
    upd: dict = {}
    note = _text(req, "note", note_max)
    detail: dict = {}
    to = st
    if action == "ack":
        if st != "new":
            raise FindingError(f"only a new finding is acknowledged; this one is {WORDS[st].lower()}", 409)
        to = "acknowledged"
    elif action == "assign":
        if st not in OPEN:
            raise FindingError(f"a {WORDS[st].lower()} finding isn't assigned", 409)
        # #484: refusals in the words of the form's labels (Who, Email, Phone, Due), never the API's field names
        name = _text(req, "owner_name", 200, required=True, label="Who")
        upd = {"owner_name": name, "owner_email": _text(req, "owner_email", 200, label="Email"),
               "owner_phone": _text(req, "owner_phone", 60, label="Phone"),
               "due_at": _when(req["due"], "Due", tz, True) if req.get("due") else f["due_at"]}
        if not upd["owner_email"] and not upd["owner_phone"]:
            raise FindingError(REACH)
        to = "assigned"
        detail = {"owner": name, "due": upd["due_at"], "how": _text(req, "how", 60) or "recorded"}
    elif action == "fixed":
        if st == "fixed":  # #625: said plainly, not "a fixed, awaiting verification finding can't be ..."
            raise FindingError("it is already reported fixed and awaits verification", 409)
        if st not in OPEN:
            raise FindingError(f"a {WORDS[st].lower()} finding can't be reported fixed", 409)
        found, done = _text(req, "found", 2000), _text(req, "done", 2000, required=True, label="What was done")
        by = _text(req, "by", 200) or actor["who"]
        upd = {"correction": _j({"at": now, "by": by, "recorded_by": actor["who"], "recorded_sub": actor.get("sub"),
                                 "found": found, "done": done, "cause": _text(req, "cause", 200),
                                 "actual_cost": _money(req, "actual_cost")}),
               "fixed_at": now, "fixed_by": by,
               "check_state": _j({"status": "waiting", "days_clear": 0, "of": rule_settings(app, f["rule_id"])["clear_days"]}
                                 if f["kind"] != "manual" else
                                 {"status": "manual", "days_clear": 0, "of": 0, "checked_at": now,
                                  "rule": "no rule checks a finding raised by hand: a person confirms it after looking "
                                          "at the equipment"})}
        to = "fixed"
        note = note or done
        detail = {"by": by, "found": found, "done": done, **({"link": actor["link"]} if actor.get("link") else {})}
    elif action == "verify":
        cs = f["check_state"] or {}
        j = None
        if st == "fixed" and cs.get("status") != "manual":
            # judgeable() decides: data that stopped since the check said ready means the clear period can't be
            # confirmed from data. The manual status (a finding raised by hand, no rule checks it) keeps today's
            # behaviour: a person confirms it after looking at the equipment.
            j = judgeable(app, f, now)
            if not j.ok:
                cs = {"status": "not_judged", "reason": f"{j.words}: {j.clock}", "code": j.code}
            elif cs.get("status") == "ready":
                # #403: the clear streak since the clock last (re)started holds no time its rule did not judge,
                # including time since the check said ready
                gaps = rule_gaps(app, f, max(f["fixed_at"] or now, (cs.get("restarted") or {}).get("until") or 0), now)
                if gaps:
                    cs = {"status": "not_judged", "code": gaps[-1]["code"],
                          "reason": "its rule did not judge it for part of the clear period: " + "; ".join(
                              g["words"] for g in gaps[-3:])}
        if st != "fixed" or cs.get("status") not in ("ready", "manual"):
            raise FindingError("\"verified\" is confirmed once the data shows the fault stayed clear: Baler proposes it "
                               "(this one is " + (WORDS[st].lower() if st != "fixed" else
                                                  cs.get("reason") or f"{cs.get('days_clear', 0)} of "
                                                  f"{cs.get('of', '?')} days clear") + ")", 409,
                               code=_refusal_code(cs) if st == "fixed" else None)
        corr = f["correction"] or {}
        same = (actor.get("sub") and actor["sub"] == corr.get("recorded_sub")) or (
            not corr.get("recorded_sub") and actor["who"] == corr.get("recorded_by"))  # a link holder has no account
        if settings(app)["confirmer_must_differ"] and same:
            raise FindingError("this site has the person who reported the fix confirm someone else's: another "
                               "operator or an admin confirms (setting findings.confirmer_must_differ)", 409)
        upd = {"verified_at": now, "verified_by": actor["who"]}
        to = "verified"
        detail = {"snapshot": cs.get("snapshot"), "coverage": cs.get("coverage"), "days_clear": cs.get("days_clear"),
                  "method": cs.get("rule"),  # the judgeable() verdict it passed, and who: stamped on its event
                  "judgeable": {"ok": True, "reason": (j.reason if j else None) or "every point present and reporting"}
                  if j else {"ok": None, "reason": "raised by hand: a person confirms it"}, "by": actor["who"]}
    elif action == "wontfix":
        if st in CLOSED:
            raise FindingError(f"this finding is already {WORDS[st].lower()}", 409)
        reason = req.get("reason")
        if reason not in WONTFIX_REASONS:
            raise FindingError("Reason is one of: " + "; ".join(WONTFIX_REASONS))
        if f["class"] == "safety" and actor.get("role") != "admin":
            raise FindingError("a health and safety finding is closed as won't fix by an admin only", 403)
        upd = {"wontfix_reason": reason, "duplicate_of": None}
        to = "wontfix"
        detail = {"reason": reason}
        if reason == DUPLICATE:  # #406: names the other finding, which then says it has a duplicate
            other = _duplicated(app, f, req.get("duplicate_of"), sc)
            upd["duplicate_of"] = other["id"]
            detail["duplicate_of"] = {"id": other["id"], "ref": f"F-{other['number']}"}
    elif action == "reopen":
        if st != "wontfix":
            raise FindingError("only a won't-fix finding is reopened", 409)
        if not note:
            raise FindingError("Why is required: say why it is reopened")
        upd = {"wontfix_reason": None, "duplicate_of": None}
        to = "new"
    elif action == "snooze":
        if f["class"] == "safety":
            raise FindingError("health and safety findings are never snoozed", 409)
        if st in CLOSED:
            raise FindingError(f"a {WORDS[st].lower()} finding isn't snoozed", 409)
        until = _when(req.get("until"), "The day", tz)
        if until <= now:
            raise FindingError("that date has already come: choose tomorrow or later")
        if until > now + 366 * 86400:
            raise FindingError("a snooze lasts a year at most")
        upd = {"snooze_until": until}
        detail = {"until": until}
    elif action == "unsnooze":
        if not f["snooze_until"]:
            raise FindingError("not snoozed", 409)
        upd = {"snooze_until": None}
    elif action == "recompute":
        with app.pool.connection() as conn:
            n, last = conn.execute("SELECT count(*), max(at) FROM finding_snapshots WHERE finding_id = ? AND kind = "
                                   "'recompute'", (fid,)).fetchone()
        if n >= MAX_RECOMPUTES:
            raise FindingError(f"a finding keeps {MAX_RECOMPUTES} recomputed snapshots at most", 409)
        if last and now - last < 3600:
            raise FindingError("recomputed less than an hour ago: once an hour at most", 409)
        body, digest = evidence(app, f, "recompute", now)
        with app.pool.connection() as conn, conn.transaction():
            ev = event(conn, fid, actor, "recomputed", st, st, note=note or "a new dated snapshot beside the original",
                       detail={"evidence": digest}, now=now)
            _store(conn, fid, "recompute", now, actor["who"], body, digest, ev)
        return load(app, fid)
    else:
        raise FindingError("no such action", 404)
    with app.pool.connection() as conn, conn.transaction():
        cur = conn.execute("SELECT state FROM findings WHERE id = ?", (fid,)).fetchone()[0]
        if cur != st:
            raise FindingError("the finding changed meanwhile: load it again", 409)
        sets = {**upd, "state": to, "updated_at": now}
        conn.execute(f"UPDATE findings SET {', '.join(k + ' = ?' for k in sets)} WHERE id = ?", (*sets.values(), fid))
        event(conn, fid, actor, {"ack": "acknowledged", "assign": "assigned", "fixed": "reported fixed",
                                 "verify": "verified", "wontfix": "won't fix", "reopen": "reopened",
                                 "snooze": "snoozed", "unsnooze": "snooze cleared"}[action], st, to, note, detail, now)
        if to not in OPEN:  # #531: an answer from a link awaiting confirmation ends here; a fixed report replaces it
            conn.execute("UPDATE finding_links SET claim = NULL WHERE finding_id = ? AND claim IS NOT NULL", (fid,))
        if action == "ack":  # #469: and its alarms, by the same person at the same time
            ack_alarms(conn, fid, actor["who"], now)
        if to in CLOSED:  # a closed finding's hand-off links stop working with it
            n = conn.execute("UPDATE finding_links SET revoked_at = ?, revoked_by = ? WHERE finding_id = ? AND "
                             "revoked_at IS NULL AND expires_at > ?", (now, actor["who"], fid, now)).rowcount
            if n:
                event(conn, fid, actor, "link withdrawn", to, to, note=f"closed as {WORDS[to].lower()}",
                      detail={"links": n}, now=now)
    if action == "verify":
        _tell_sender(app, fid, "verified")
    return load(app, fid)


# #572: the steps whose meaning is the same for many findings; "fixed" (a repair report) and a duplicate (names one
# other finding) are one finding's own
BULK_ACTIONS = ("ack", "assign", "snooze", "wontfix")
BULK_MAX = 200
NOT_FOUND = "no such finding"  # what the single route says of one the caller can't see: the same here


def bulk(app, ids, action: str, req: dict, actor: dict, sc, now: float | None = None) -> dict:
    """#572: one step on many findings, each exactly as act() takes it alone (its own checks, transaction and
    history line), in turn. Not all-or-nothing: each is done or refused with the reason in words; one the caller
    can't see is refused as not found. Raises FindingError for a request that is wrong as a whole."""
    if action not in BULK_ACTIONS:
        raise FindingError("one of Acknowledge, Assign, Snooze or Won't fix is taken on many findings at once")
    if action == "wontfix" and req.get("reason") == DUPLICATE:
        raise FindingError("a duplicate names the one finding it duplicates: close each from its own page")
    if (not isinstance(ids, list) or not ids
            or not all(isinstance(i, int) and not isinstance(i, bool) and 0 < i < 2**31 for i in ids)):
        raise FindingError("ids is a list of findings' ids")
    ids = list(dict.fromkeys(ids))
    if len(ids) > BULK_MAX:
        raise FindingError(f"at most {BULK_MAX} findings at once: {len(ids)} were chosen")
    done, refused = [], []
    for fid in ids:
        f = load(app, fid)
        if f is None or not visible(sc, f):
            refused.append({"id": fid, "error": NOT_FOUND})
            continue
        ref = f"{site_short(app, f['site'])} F-{f['number']}".strip()
        try:
            act(app, fid, action, req, actor, now=now, sc=sc)
        except FindingError as exc:
            refused.append({"id": fid, "ref": ref, "error": str(exc)})
            continue
        done.append({"id": fid, "ref": ref})
    return {"action": action, "done": done, "refused": refused,
            "says": f"{len(done)} done, {len(refused)} refused"}


def edit(app, fid: int, req: dict, actor: dict, now: float | None = None) -> dict:
    """The fields a person keeps (severity class, owner, due date, action, measure, work order): each change is in
    the history with old and new value. The frozen evidence has no field here."""
    now = now or time.time()
    f = load(app, fid)
    if f is None:
        raise FindingError("no such finding", 404)
    bad = set(req) - set(EDITABLE) - {"note"}
    if bad:
        raise FindingError(f"{', '.join(sorted(bad))} can't be changed: the evidence a finding was judged with is "
                           "frozen; recompute adds a snapshot")
    upd = {}
    if "class" in req:
        if req["class"] not in CLASSES:
            raise FindingError("class is one of " + ", ".join(CLASSES))
        if f["class"] == "safety" and req["class"] != "safety" and actor.get("role") != "admin":
            raise FindingError("a health and safety finding is moved out of that class by an admin only", 403)
        upd["class"] = req["class"]
        if req["class"] == "safety" and f["snooze_until"]:
            upd["snooze_until"] = None  # health and safety findings are never snoozed
    for k, n in (("owner_name", 200), ("owner_email", 200), ("owner_phone", 60), ("action", 2000), ("work_order", 200)):
        if k in req:
            upd[k] = _text(req, k, n)
    if "due" in req:
        upd["due_at"] = _when(req["due"], "due", site_tz(app, f["site"] or None), True) if req["due"] else None
    if "measure" in req:
        m = req["measure"]
        if m is not None and (not isinstance(m, dict) or set(m) - set(MEASURE_KEYS)):
            raise FindingError("measure is {" + ", ".join(MEASURE_KEYS) + "}")
        clean = {}
        for k, v in (m or {}).items():
            if k in ("annual_energy", "annual_cost", "implementation_cost"):
                if v is not None and (isinstance(v, bool) or not isinstance(v, (int, float)) or not math.isfinite(v)):
                    raise FindingError(f"measure.{k} is a number")
            elif v is not None and not isinstance(v, str):
                raise FindingError(f"measure.{k} is text")
            clean[k] = v.strip()[:2000] if isinstance(v, str) else v
        upd["measure"] = _j(clean) if clean else None
    changes = {k: (f.get(k) if k != "measure" else f["measure"], v if k != "measure" else (json.loads(v) if v else None))
               for k, v in upd.items()}
    changes = {k: (a, b) for k, (a, b) in changes.items() if a != b}
    if not changes:
        return f
    with app.pool.connection() as conn, conn.transaction():
        sets = {k: upd[k] for k in changes} | {"updated_at": now}
        conn.execute(f"UPDATE findings SET {', '.join(k + ' = ?' for k in sets)} WHERE id = ?", (*sets.values(), fid))
        event(conn, fid, actor, "changed", f["state"], f["state"], _text(req, "note"),
              {k: {"from": a, "to": b} for k, (a, b) in changes.items()}, now)
    return load(app, fid)


def mark_held(app, rows: list[dict], end: float | None = None, now: float | None = None) -> None:
    """OP-6: each fault-history row (rule_id, equip) a finding already holds gets "finding": {id, ref}, so its
    button opens that finding instead of raising one; #472: with the finding's state in its own words (state_word,
    now_words, not_now: fault_dates.not_now, as the finding says it). A row not open whose fault ended inside the
    range (`end`, its end in epoch seconds) gets "ended" and "ended_words" ("stopped <time>", the site's clock):
    its end as fault_dates says it (#472 review M3: the finding's end, or for a fault no finding holds
    fault_dates.alarm_ends), never worked out again from the row's own intervals. The findings' words come from
    states(): a fixed number of queries for any number of rows (H4)."""
    from baler.single import access, fault_dates

    now = now or time.time()
    keys = {(r["rule_id"], access.to_uri(f"@{r['equip']}")) for r in rows if r.get("rule_id") and r.get("equip")}
    if not keys:
        return
    with app.pool.connection() as conn:
        held = {(rid, subj): fid for fid, rid, subj in conn.execute(
            "SELECT id, rule_id, subject FROM findings WHERE kind != 'manual' AND rule_id IS NOT NULL")
            if (rid, subj) in keys}
    pub = states(app, list(held.values()), now)
    ends = fault_dates.alarm_ends(app, keys - set(held))
    for r in rows:
        if not (r.get("rule_id") and r.get("equip")):
            continue
        k = (r["rule_id"], access.to_uri(f"@{r['equip']}"))
        p = pub.get(held[k]) if k in held else None
        last = (p["end"] if not p["occurring"] else None) if p else ends.get(k)
        if not r.get("open") and last is not None and (end is None or last < end - 1):
            site = access.to_uri("@" + r["site"]) if r.get("site") else None
            r["ended"] = last
            r["ended_words"] = f"stopped {local(last, site_tz(app, site))}"
        if p:
            r["finding"] = {"id": p["id"], "ref": p["ref"], "site_ref": p["site_ref"], "state_word": p["state_word"],
                            "now_words": (p.get("judgeable") or {}).get("now_words"), "not_now": p.get("not_now")}


def raise_finding(app, req: dict, actor: dict, sc, now: float | None = None) -> tuple[dict, bool]:
    """CX-2: a person raises a finding from a fault ({rule_id, equip}) or by hand ({equip, title, ...}). From a
    fault that already has one, that one (created False)."""
    from baler import haystack_api as ha
    from baler.single import access

    now = now or time.time()
    equip = _text(req, "equip", 500, required=True)
    uri = access.to_uri(equip)
    if access.limited(sc) and not sc.allows(uri):
        raise FindingError(f"no such equipment: {equip}", 404)
    rec = _records(app, [uri]).get(uri)
    if rec is None:
        raise FindingError(f"no such equipment: {equip}", 404)
    site = uri if "site" in rec else (_ref_uri(rec.get("siteRef")) or "")
    site_dis = _dis(_records(app, [site]).get(site)) if site else ""
    rule_id = _text(req, "rule_id", 300)
    if rule_id:
        rule = all_rules(app).get(rule_id)
        with app.pool.connection() as conn:  # of a pack rule, whichever of its rows raised it (#396), as sync finds it
            got = conn.execute(f"SELECT {', '.join(COLS)} FROM findings WHERE subject = ? AND kind != 'manual' AND "
                               "(rule_id = ? OR (pack_rule IS NOT NULL AND pack_rule = ?)) ORDER BY rule_id = ? DESC, "
                               "id LIMIT 1", (uri, rule_id, (rule or {}).get("pack_rule"), rule_id)).fetchone()
        if got:
            return load(app, _adopt(app, _row(got), rule_id, now)["id"]), False
        if rule is None:
            raise FindingError("no such rule", 404)
        pts = [u for u, (e, _s) in _point_map(app).items() if e == uri] or [uri]
        from baler.single import fault_validity

        with app.pool.connection() as conn:  # a period stored a moment ago: its flag first
            fault_validity.stamp(app, conn, f"rule_id = ? AND point_uri IN ({','.join('?' * len(pts))})",
                                 (rule_id, *pts))
        rows = _alarm_rows(app, rule_id, pts, 0, now, valid_only=True)
        if not rows:
            if _alarm_rows(app, rule_id, pts, 0, now):
                raise FindingError("that fault was judged on stale data, not valid inputs: not a building fault", 409)
            raise FindingError("that rule has no fault on this equipment to raise", 404)
        cls = classify(app, rule, rule_id)
        try:  # the same kind sync gives it (a data-health fault is a data item, OP-6), judged by judgeable()
            fid = _create(app, site=site, kind="data" if cls == "data" else "rule", rule_id=rule_id, subject=uri,
                          title=f"{_dis(rec)}: {rule.get('name') or rule_id}", equip_dis=_dis(rec),
                          location=location_of(app, rec, site_dis), cls=cls, first_seen=min(r[2] for r in rows),
                          last_seen=max((r[3] or now) for r in rows), occurring=any(r[3] is None for r in rows),
                          actor=actor, now=now, action=action_for(rule.get("pack_rule"), rec),
                          flagged=sorted({r[1] for r in rows}), occ=[(r[5], r[1], r[2]) for r in rows])
        except sqlite3.IntegrityError:  # the minute's sync raised it a moment ago: that one
            with app.pool.connection() as conn:
                got = conn.execute("SELECT id FROM findings WHERE rule_id = ? AND subject = ? AND kind != 'manual'",
                                   (rule_id, uri)).fetchone()
            return load(app, got[0]), False
        return load(app, fid), True
    title = _text(req, "title", 300, required=True)
    cls = req.get("class") or "equipment"
    if cls not in CLASSES:
        raise FindingError("class is one of " + ", ".join(CLASSES))
    pts = [access.to_uri(p) for p in (req.get("points") or []) if isinstance(p, str)][:MAX_POINTS]
    if access.limited(sc) and any(not sc.allows(p) for p in pts):
        raise FindingError("no such point", 404)
    start = _when(req["since"], "since") if req.get("since") else now - 86400
    fid = _create(app, site=site, kind="manual", rule_id=None, subject=uri, title=f"{_dis(rec)}: {title}",
                  equip_dis=_dis(rec), location=location_of(app, rec, site_dis), cls=cls, first_seen=start,
                  last_seen=now, occurring=False, actor=actor, now=now, action=_text(req, "action"),
                  flagged=pts or [ha.ref_to_uri(r["id"].id) for r in app.backend.read_filter(
                      f"point and his and equipRef=={_hq.ref(ha.uri_to_ref(uri))}", MAX_POINTS)] if "equip" in rec else pts)
    return load(app, fid), True


# ------------------------------------------------------------------ reading

def visible(sc, f: dict) -> bool:
    from baler.single import access

    if not access.limited(sc):
        return True
    return f["site"] in sc.sites and (not f["subject"].startswith("urn:") or sc.allows(f["subject"]))


# the action of the event that produces each kind of snapshot (findings_events): a snapshot is presented as evidence
# only when its event is there and says so
PRODUCED_BY = {"creation": "created", "recurrence": "recurred", "verification": "verified proposed",
               "recompute": "recomputed", "history": "history"}
UNLINKED = "unlinked evidence, not used"
CHART_OF = {"Evidence": ("creation", "recurrence", "recompute", "history"), "After the fix": ("verification",)}


def no_chart_why(full: dict, label: str) -> str | None:
    """When a chart (label: "Evidence" or "After the fix") has no linked snapshot to draw from but an unlinked one of
    its kind is there: the words every surface says in its place, never only a checksum line."""
    loose = [u for u in full.get("unlinked_evidence") or [] if u["kind"] in CHART_OF[label]]
    if not loose:
        return None
    return (f"{label} chart not shown: no linked snapshot to draw it from; "
            + "; ".join(f"{u['kind']} snapshot {u['id']} is {u['unlinked']}" for u in loose))


def _producer(conn, fid: int, r: dict, legacy_to: int | None) -> tuple[str | None, int | None]:
    """(why snapshot `r` is not evidence, or None; the event that produced it). Its producing event (r["event_id"])
    must be this finding's, of the action its kind is produced by, at the same moment, and name its checksum; a
    verification's must carry the judgeable() verdict it passed, ok; and the record must still match its checksum.
    A snapshot stored before the link (the migration recorded legacy_to, and 1 <= id <= legacy_to) is matched to
    its event by finding, action and moment instead; with no migration recorded there is no such snapshot."""
    want = PRODUCED_BY.get(r["kind"])
    if want is None:
        return f"no event produces a {r['kind']} snapshot", None
    if not r["intact"]:
        return "its body does not match its checksum", None
    if r["event_id"] is None:
        if legacy_to is not None and 1 <= r["id"] <= legacy_to:
            got = conn.execute("SELECT id FROM finding_events WHERE finding_id = ? AND action = ? AND at = ? ORDER BY "
                               "id LIMIT 1", (fid, want, r["at"])).fetchone()
            if got:
                return None, got[0]
        return "no event produced it", None
    ev = conn.execute("SELECT finding_id, action, at, detail FROM finding_events WHERE id = ?",
                      (r["event_id"],)).fetchone()
    if ev is None:
        return "the event it names is not in the history", None
    detail = json.loads(ev[3]) if ev[3] else {}
    if ev[0] != fid or ev[1] != want or ev[2] != r["at"]:
        return f"its event is not this finding's {want!r} at its moment", None
    if detail.get("evidence") != r["checksum"]:
        return "its event names other evidence", None
    if r["kind"] == "verification" and (detail.get("judgeable") or {}).get("ok") is not True:
        return "its event carries no judgeable verdict it passed", None
    return None, r["event_id"]


def _links(conn, fid: int, rows: list[dict]) -> dict[int, str | None]:
    """{snapshot id: why it is not evidence, or None}. One event produces one snapshot: of the intact records that
    claim the same event, the lowest id is its snapshot; every other claimant is not evidence."""
    got = conn.execute("SELECT v FROM meta WHERE k = 'snapshot_links_from'").fetchone()
    legacy_to = int(got[0]) if got else None
    why, taken = {}, {}
    for r in sorted(rows, key=lambda x: x["id"]):
        w, ev = _producer(conn, fid, r, legacy_to)
        if w is None and ev in taken:
            w = f"its event already produced snapshot {taken[ev]}"
        elif w is None:
            taken[ev] = r["id"]
        why[r["id"]] = w
    return why


_ASK = object()  # snapshots(): whether its finding is withheld, not given: decided there (withheld_gate)
# #408: what a snapshot's assumptions say about money (costs(), evidence()): left out when it is shown withheld
COST_ASSUMPTIONS = ("cost per hour", "hours priced", "a year", "site calendar", "tariff")
COST_WITHHELD = "withheld: its unit is marked as serving clinical rooms"


def snapshots(app, fid: int, with_series: bool = True, unlinked: bool = False, withheld=_ASK) -> list[dict]:
    """A finding's frozen snapshots, oldest first; each says whether it still matches its checksum (intact). Only
    the snapshots an event of this finding produced (_links) are its evidence; unlinked=True gives the others
    instead, each with why (UNLINKED: shown as such, never as the finding's chart). #408: `withheld`, its finding's
    words from withheld_gate (None: not withheld), else decided here; a withheld one's snapshots are shown through
    withhold_snapshot (no cost, no money assumptions, no rule description), the stored ones never rewritten."""
    with app.pool.connection() as conn:
        rows = frozen.list_by_owner(conn, "finding_snapshots", fid)
        why = _links(conn, fid, rows)
        if withheld is _ASK:
            got = conn.execute("SELECT kind, rule_id, subject, site FROM findings WHERE id = ?", (fid,)).fetchone()
    if withheld is _ASK:
        withheld = withheld_gate(app)(dict(zip(("kind", "rule_id", "subject", "site"), got))) if got else None
    out = []
    for r in rows:
        if (why[r["id"]] is not None) != unlinked:
            continue
        e = r["body"]
        if not with_series:
            e["series"] = [{k: v for k, v in s.items() if k not in ("t", "v")} for s in e.get("series") or []]
        extra = {"unlinked": f"{UNLINKED}: {why[r['id']]}"} if unlinked else {}
        s = {**e, "id": r["id"], "kind": r["kind"], "at": r["at"], "who": r["who"], "checksum": r["checksum"],
             "intact": r["intact"], **extra}  # the record's own fields last: a body can't speak for them
        out.append(withhold_snapshot(s, withheld) if withheld else s)
    return out


def withhold_snapshot(s: dict, words: str) -> dict:
    """#408: a snapshot of a withheld finding as shown (its stored body is never rewritten): no cost (the one worked
    out when it was taken), no assumption about money, and not its rule's description, which is the advice of a rule
    that no longer judges the unit (a setback, fewer hours); "withheld" says so. Its window, readings, data and
    checksum stay: they are what was recorded."""
    return {**s, "withheld": words, "cost": {"costed": False, "withheld": True, "why": COST_WITHHELD},
            "assumptions": [a for a in s.get("assumptions") or [] if a.get("what") not in COST_ASSUMPTIONS],
            "rule": {**{k: v for k, v in (s.get("rule") or {}).items() if k not in ("description", "thresholds")},
                     "withheld": words}}


FOUND, DONE = "What was found", "What was done"  # #483: a repair's two texts, as every surface labels them


def repair_says(c: dict | None, note: str | None = None) -> list[list[str]]:
    """#483: a repair's texts, each with its label: what was found and what was done (a correction, or the detail of
    its "reported fixed" event); `note`, for an event stored without them, is what was done."""
    c = c or {}
    out = [[label, c[k]] for k, label in (("found", FOUND), ("done", DONE)) if c.get(k)]
    return out or ([[DONE, note]] if note else [])


def link_claims(app, f: dict, tz: str) -> list[dict]:
    """#531: the answers link holders gave on an open finding that await someone at the site: who (the name the link
    was sent to), what, their note and when; with the won't-fix reason Confirm closes it with."""
    if f["state"] not in OPEN:
        return []
    with app.pool.connection() as conn:
        rows = conn.execute("SELECT id, name, claim FROM finding_links WHERE finding_id = ? AND claim IS NOT NULL "
                            "ORDER BY id", (f["id"],)).fetchall()
    out = []
    for lid, name, raw in rows:
        c = json.loads(raw)
        if c.get("status") == "pending" and c.get("kind") in CLAIMS:
            words, reason = CLAIMS[c["kind"]]
            out.append({"link": lid, "by": name, "kind": c["kind"], "words": words, "reason": reason,
                        "note": c.get("note"), "at": c.get("at"), "at_local": local(c.get("at"), tz)})
    return out


NO_REASON = "reason not recorded"  # #482: a won't-fix closed without its reason stored


def wontfix_words(f: dict) -> str | None:
    """#482: why a won't-fix finding was closed, as every surface says it (the finding, the Closed list, both
    exports): its stored reason, else NO_REASON. None for a finding not closed as won't fix."""
    if f.get("state") != "wontfix":
        return None
    return f.get("wontfix_reason") or NO_REASON


# #469: what a person decided on a finding, said beside its alarms, its unit and its fault rows on the other pages
_DECIDED = "f.id, f.number, f.site, f.state, f.snooze_until, f.wontfix_reason, f.duplicate_of, f.rule_id, f.subject"
FALSE_FINDING = "false finding (sensor or data)"  # closed for this reason: set aside, never called an accepted fault
FLAGS = "; the rule still flags it"  # said after it only where its rule's verdict now is that it is on
# a won't-fix that is a duplicate is no decision about the fault: the finding it duplicates holds it, open or not
_NOT_DUP = "NOT (f.state = 'wontfix' AND (f.duplicate_of IS NOT NULL OR f.wontfix_reason = 'duplicate'))"


def _decided(app, r, now: float, shorts: dict) -> dict:
    fid, number, site, state, until, reason, _dup, _rule, _subject = r
    if site not in shorts:
        shorts[site] = (site_short(app, site), site_tz(app, site or None))
    short, tz = shorts[site]
    ref = f"F-{number}"
    closed = state == "wontfix"  # never a duplicate here (_NOT_DUP)
    out = {"id": fid, "ref": ref, "site_ref": f"{short} {ref}".strip(), "state": state, "closed": closed,
           "set_aside": closed and reason == FALSE_FINDING, "accepted": closed and reason != FALSE_FINDING,
           "snoozed_until": until if until and until > now and state not in CLOSED else None}
    out["snoozed_local"] = local(out["snoozed_until"], tz)
    if out["set_aside"]:
        out["reason"] = reason
        out["words"] = f"closed as a {FALSE_FINDING}"  # what the rule says now is the caller's to add (FLAGS)
    elif out["accepted"]:
        out["reason"] = reason or NO_REASON
        out["words"] = f"won't fix: {out['reason']}"
    elif out["snoozed_until"]:
        out["words"] = f"snoozed until {out['snoozed_local']}"
    if out.get("words"):
        out["line"] = f"{ref} {out['words']}"
    return out


def decided_by_alarm(app, aids, now: float | None = None) -> dict[int, dict]:
    """#469: {alarm id: what the finding holding it says a person decided} for the Alarms list: its ref, whether it
    was closed as won't fix (accepted, with its reason) and until when it is snoozed, in its site's clock."""
    now = now or time.time()
    aids = sorted(set(aids))
    out: dict[int, dict] = {}
    shorts: dict = {}
    with app.pool.connection() as conn:
        for i in range(0, len(aids), 500):
            part = aids[i:i + 500]
            for aid, *r in conn.execute(
                    f"SELECT o.alarm_id, {_DECIDED} FROM finding_occurrences o CROSS JOIN findings f ON f.id = "
                    f"o.finding_id WHERE f.kind != 'manual' AND {_NOT_DUP} AND o.alarm_id IN ({','.join('?' * len(part))}) "
                    "ORDER BY f.state = 'wontfix' DESC", part):  # held by an open finding too: the open one says
                out[aid] = _decided(app, r, now, shorts)
    return out


def decided_by_fault(app, keys, now: float | None = None) -> dict[tuple, dict]:
    """#469: the same for fault rows, by (rule id, unit URI)."""
    now = now or time.time()
    keys = set(keys)
    if not keys:
        return {}
    shorts: dict = {}
    with app.pool.connection() as conn:
        rows = conn.execute(f"SELECT {_DECIDED} FROM findings f WHERE f.kind != 'manual' AND f.rule_id IS NOT NULL "
                            f"AND {_NOT_DUP} AND (f.state = 'wontfix' OR f.snooze_until > ?)", (now,)).fetchall()
    return {(r[7], r[8]): _decided(app, r, now, shorts) for r in rows if (r[7], r[8]) in keys}


def accepted_alarms(app) -> set[int]:
    """#469: the alarms that only findings closed as won't fix hold (accepted, or set aside as false findings; never
    a duplicate, whose fault the finding it duplicates holds): the faults left out of a dashboard's hours."""
    with app.pool.connection() as conn:
        return {a for (a,) in conn.execute(
            "SELECT DISTINCT o.alarm_id FROM finding_occurrences o JOIN findings f ON f.id = o.finding_id WHERE "
            f"f.state = 'wontfix' AND {_NOT_DUP} AND f.kind != 'manual' AND NOT EXISTS (SELECT 1 FROM "
            "finding_occurrences p JOIN findings g ON g.id = p.finding_id WHERE p.alarm_id = o.alarm_id AND (g.state "
            "!= 'wontfix' OR g.duplicate_of IS NOT NULL OR g.wontfix_reason = 'duplicate'))")}


def accepted_units(app, site: str, now: float | None = None) -> dict[str, list[dict]]:
    """#469: {unit URI: what was decided} for a site's findings closed as won't fix whose fault was on when last
    seen (a duplicate is not: the finding it duplicates says the fault), each with judgeable()'s two verdicts now:
    "on" (its fault is on: the only time a surface may say so) and "ok"; not ok, "not_judged" says why."""
    now = now or time.time()
    shorts: dict = {}
    with app.pool.connection() as conn:
        rows = conn.execute(f"SELECT {_DECIDED} FROM findings f WHERE f.site = ? AND f.state = 'wontfix' AND f.kind "
                            f"= 'rule' AND f.occurring = 1 AND {_NOT_DUP} ORDER BY f.number",
                            (site,)).fetchall()
    out: dict[str, list[dict]] = {}
    for r in rows:
        j = judgeable(app, load(app, r[0]), now)
        out.setdefault(r[8], []).append({**_decided(app, r, now, shorts), "on": j.on, "ok": j.ok,
                                         "not_judged": None if j.ok or j.on else (j.words or "not judged")})
    return out


def ack_alarms(conn, fid: int, who: str, now: float) -> int:
    """#469: a finding acknowledged acknowledges the alarms it holds that nobody has, with the same who and when."""
    return conn.execute("UPDATE alarms SET acked_at = ?, acked_by = ? WHERE acked_at IS NULL AND id IN (SELECT "
                        "alarm_id FROM finding_occurrences WHERE finding_id = ?)", (now, who, fid)).rowcount


def alarm_mutes(app, fid: int, now: float, tz: str) -> list[dict]:
    """#469: the mutes in force on the alarms a finding holds (an alarm's mute is not the finding's snooze)."""
    from baler.single import mutes

    muted = mutes.active(app, now)
    if not muted:
        return []
    with app.pool.connection() as conn:
        ids = [a for (a,) in conn.execute("SELECT DISTINCT alarm_id FROM finding_occurrences WHERE finding_id = ? "
                                          "ORDER BY alarm_id", (fid,))]
    return [{"alarm_id": a, "who": muted[a]["who"], "reason": muted[a]["reason"], "until": muted[a]["until"],
             "until_local": local(muted[a]["until"], tz)} for a in ids if a in muted]


# #479: what a hand-off's email did, as every surface says it: "emailed" only when the mail layer accepted it
NO_MAIL = "email is not set up on this server: pass the link and text on yourself"  # a send's stored error then
NOT_EMAILED = "link made, not emailed"


def delivery(detail: dict | None) -> dict:
    """#479: a "sent" event's email, from what it stored (emailed, error; never stored again): {state, words}.
    emailed: the mail layer accepted it; not_set_up: no mail server; failed: the mail layer refused it, with its
    reason; not_recorded: an event that stored neither."""
    d = detail or {}
    if d.get("emailed") is True:
        return {"state": "emailed", "words": "emailed"}
    if "emailed" not in d:
        return {"state": "not_recorded", "words": "link made, delivery not recorded"}
    err = d.get("error") or ""
    if err == NO_MAIL:
        return {"state": "not_set_up", "words": f"{NOT_EMAILED} (email is not set up on this server)"}
    if not err:  # not emailed, and no reason stored
        return {"state": "failed", "words": NOT_EMAILED}
    return {"state": "failed", "words": f"{NOT_EMAILED}: the email failed ({err})"}


def sent_words(detail: dict | None) -> str:
    """#479: a hand-off in one line, with its person: "emailed to Ann <ann@example.com>", "link made, not emailed
    (email is not set up on this server) for Ann <ann@example.com>"."""
    d = detail or {}
    who = str(d.get("to") or "someone") + (" <" + str(d["email"]) + ">" if d.get("email") else "")
    dv = delivery(d)
    return f"emailed to {who}" if dv["state"] == "emailed" else f"{dv['words']}, for {who}"


def wontfix_line(p: dict, sites: bool = False) -> str | None:
    """#482, #406: a public() record's won't-fix reason in one line, with the finding it duplicates ("duplicate of
    F-12"; `sites`: with its site's short name, as a list across sites numbers it)."""
    dup = p.get("duplicate_of")
    if not p.get("wontfix_words") or not dup:
        return p.get("wontfix_words")
    return f"{p['wontfix_words']} of {dup['site_ref' if sites else 'ref']}"


def _says(action: str, note: str | None, detail: dict | None) -> list[list[str]]:
    """What a history line records beyond its action and note, each part labelled, as the page, the spreadsheet and
    the PDF print it: derived from what the event stored, never stored again."""
    if action == "reported fixed":
        return repair_says(detail, note)
    if action in ("proposed", "proposal rejected") and (detail or {}).get("words"):  # #531: a link holder's answer
        return [["Answer", detail["words"]]]
    if action == "won't fix":
        dup = (detail or {}).get("duplicate_of") or {}
        return [["Reason", (detail or {}).get("reason") or NO_REASON]] + (
            [["Duplicate of", dup["ref"]]] if dup.get("ref") else [])
    return []


def says_text(e: dict) -> str:
    """A history line's note and labelled parts as one text (the spreadsheet's and the PDF's Note)."""
    parts = [f"{label}: {text}" for label, text in e.get("says") or []]
    note = e.get("note")
    if note and not any(text == note for _l, text in e.get("says") or []):
        parts.append(note)
    return "; ".join(parts)


def history(app, fid: int) -> list[dict]:
    return histories(app, [fid]).get(fid, [])


def histories(app, fids: list[int]) -> dict[int, list[dict]]:
    """{finding id: its history, oldest first} for many findings in one query per 500 (#533: a unit's page)."""
    fids = sorted(set(fids))
    rows = []
    with app.pool.connection() as conn:
        for x in range(0, len(fids), 500):
            part = fids[x:x + 500]
            rows += conn.execute("SELECT id, at, who, who_kind, action, from_state, to_state, note, detail, finding_id "
                                 f"FROM finding_events WHERE finding_id IN ({','.join('?' * len(part))}) ORDER BY id",
                                 part).fetchall()
    out: dict[int, list[dict]] = {}
    for i, at, w, k, a, fr, to, n, d, fid in rows:
        det = json.loads(d) if d else None
        det_d = det if isinstance(det, dict) else None
        out.setdefault(fid, []).append({
            "id": i, "at": at, "who": w, "who_kind": k, "action": a, "from": fr, "to": to, "note": n,
            "detail": det, "says": _says(a, n, det_d),
            # what the line says it did: a hand-off by what its email did (#479), never "sent" alone
            "what": delivery(det_d)["words"] if a == "sent" else a})
    return out


def data_gap(app, f: dict, now: float) -> dict | None:
    """judgeable()'s input, private to it: a rule finding (open or fixed) or a fixed data finding whose points have
    stopped reporting (any with no reading for not_reporting_minutes, or never stored) or are no longer in the model.
    A finding with no points recorded is a gap too: unknown is not judged. None when all report."""
    if f["kind"] == "manual" or f["state"] not in (*OPEN, "fixed"):
        return None
    pts = _snap_points(app, f["id"])  # which points the finding is about; never whether they exist or report
    # whether each exists: resolved live against the graph now (a point no longer in it is unknown: not judged).
    # After the merge onto single-node this lookup moves to point_status.
    live = _point_map(app)
    gone = [u for u in pts if u not in live]
    if f["kind"] == "data" and f["state"] != "fixed":  # an open data item says itself whether its points report
        return {"points": len(gone), "of": len(pts), "since": None, "since_local": None, "gone": len(gone),
                "stale": gone, "gone_uris": gone, "last": {}} if gone else None
    if not pts:
        return {"points": 0, "of": 0, "since": None, "since_local": None, "stale": [], "gone_uris": [], "last": {}}
    limit = now - settings(app)["not_reporting_minutes"] * 60
    last: dict = {}
    pre = _PRE.get()
    if pre is not None and f["id"] in pre["snap"]:  # read once for a whole list (_prefetch)
        last = {u: pre["last"].get(u) for u in pts}
        pts_read: list = []
    else:
        pts_read = pts
    if pts_read:
        with app.pool.connection() as conn:
            for i in range(0, len(pts_read), 500):
                part = pts_read[i:i + 500]
                for uri, ms in conn.execute(
                        f"SELECT uri, last_ts FROM points WHERE uri IN ({','.join('?' * len(part))})", part):
                    last[uri] = ms / 1000 if ms is not None else None
    stale = [u for u in pts if u in gone or last.get(u) is None or last[u] < limit]
    if not stale:
        return None
    since = max((last.get(u) or 0) for u in stale if u not in gone) if len(gone) < len(stale) else None
    return {"points": len(stale), "of": len(pts), "since": since or None, "gone": len(gone),
            "since_local": local(since or None, site_tz(app, f["site"] or None)), "stale": stale, "gone_uris": gone,
            "last": {u: last.get(u) for u in stale}}


GAP_REASON = "of the finding's points not reporting"  # judgeable()'s reason for data that stopped (causes reads it)


def gap_words(gap: dict) -> str:
    """'not judged since …' for a finding whose data stopped (data_gap)."""
    if not gap["of"]:
        return "not judged: no points were recorded with it"
    if gap.get("gone"):
        return f"not judged: {gap['gone']} of {gap['of']} of its points no longer in the model"
    when = gap["since_local"] or "no readings stored"
    return f"not judged since {when} ({gap['points']} of {gap['of']} of its points not reporting)"


def _on_points(app, fid: int, opened_by: float | None = None) -> set[str]:
    """The finding's points with a fault open on them now (opened_by: one open since that time or before)."""
    pre = _PRE.get()
    if opened_by is None and pre is not None and fid in pre["snap"]:  # read once for a whole list (_prefetch)
        return set(pre["on"].get(fid, ()))
    with app.pool.connection() as conn:
        return {u for (u,) in conn.execute(
            "SELECT DISTINCT o.point_uri FROM finding_occurrences o JOIN alarms a ON a.id = o.alarm_id LEFT JOIN "
            "alarms p ON p.id = a.continues WHERE o.finding_id = ? AND a.cleared_at IS NULL AND o.ended IS NULL AND (? IS NULL OR "
            "coalesce(p.opened_at, a.opened_at) <= ?)",
            (fid, opened_by, opened_by))}


def _point_names(app, f: dict, uris: list[str], bare: str | None = None) -> dict[str, str]:
    """A point's name for the words: its record's dis, else (no longer in the model) the one its first snapshot
    froze, else its id (`bare`, when given, in place of the id)."""
    recs = _records(app, uris)
    out = {u: _dis(recs.get(u)) for u in uris if recs.get(u)}
    missing = [u for u in uris if u not in out]
    if missing:
        with app.pool.connection() as conn:
            for u, d in conn.execute(
                    "SELECT json_extract(s.value, '$.point'), json_extract(s.value, '$.dis') FROM finding_snapshots, "
                    "json_each(finding_snapshots.evidence, '$.series') s WHERE finding_id = ? AND "
                    "json_valid(finding_snapshots.evidence)", (f["id"],)):
                if u in missing and d and u not in out:
                    out[u] = str(d)
    return {u: out.get(u) or (bare if bare is not None else u.rsplit("/", 1)[-1]) for u in uris}


NO_NAME = "a point with no name"


def at_fault(app, f: dict) -> str:
    """#481: what is at fault, in plain words: the finding's flagged points by name (_snap_points, the points the
    repair link's chart marks "flagged", named as its lines are), never an id. A finding with no point of its own
    names the unit, never a point: one raised by hand charts the unit's points but flags none of them."""
    pts = [u for u in (_snap_points(app, f["id"]) if f.get("id") and f.get("kind") != "manual" else [])
           if u != f.get("subject")]
    if not pts:
        return f"{f.get('equip_dis') or 'the unit'} as a whole (no single point)"
    pre = _PRE.get()
    known = pre.get("names", {}) if pre is not None else {}
    names = {u: known[u] for u in pts if known.get(u)}
    left = [u for u in pts if u not in names]
    if left:
        names.update(_point_names(app, f, left, NO_NAME))  # #632: a name that is the end of its id is still its name
    said = list(dict.fromkeys(names[u] for u in pts))
    return ", ".join(said[:3]) + (f" and {len(said) - 3} more" if len(said) > 3 else "")


def _partial(app, f: dict, gap: dict) -> str:
    """"1 of 2 points; AHU-1 DAT no longer in the model": which points a "fault now" was judged without."""
    tz = site_tz(app, f["site"] or None)
    names = _point_names(app, f, gap["stale"])
    gone = set(gap["gone_uris"])
    said = [f"{names[u]} no longer in the model" if u in gone else
            f"{names[u]} not reporting since {local(gap['last'].get(u), tz)}" if gap["last"].get(u) else
            f"{names[u]} has no readings stored" for u in gap["stale"]]
    more = f"; and {len(said) - 2} more" if len(said) > 2 else ""
    return f"{gap['of'] - gap['points']} of {gap['of']} points; " + "; ".join(said[:2]) + more


@dataclass(frozen=True)
class Judgeable:
    """judgeable()'s answer, two verdicts. The ASYMMETRY RULE, for a finding over several points under partial data:

    ok, the NEGATIVE verdict ("not happening now", cleared, the clear-period clock advancing, "ready", verify): every
      one of its points present in the model and reporting. False: no surface says "Ready to confirm", "not
      happening now" or offers to confirm, no step or check moves the finding to ready or verified, and the
      clear-period clock is stopped. Default-deny.
    on, the POSITIVE verdict ("fault now"): at least one point present and reporting shows the fault. Points missing
      or stopped beside it don't negate it, but it is partial: `partial` says which ("1 of 2 points; AHU-1 DAT no
      longer in the model"), and every surface says it with the fault (fault_now, now_words).
    Every point stopped or missing: neither.

    words: what every surface says when not ok ("not judged since ..."); reason: why, in a few words; since: the
    last reading (epoch s) or None."""
    ok: bool
    since: float | None = None
    since_local: str | None = None
    reason: str | None = None
    words: str | None = None
    restarts: bool = False  # not ok for a gap that has closed: the clear-period clock restarts (clear_check)
    on: bool = False
    partial: str | None = None
    persists: str | None = None  # fixed, and the fault on since (on): the one sentence every surface says
    code: str | None = None  # not ok: why, as a unit_health.REASONS code (its own rule's, or finding_not_judged)

    def __post_init__(self):
        if not self.ok and self.code is None:
            object.__setattr__(self, "code", "finding_not_judged")

    @property
    def clock(self) -> str | None:
        """What not ok means for a fixed finding's clear-period clock, in the words every surface uses."""
        return None if self.ok else "the clear-period clock " + (
            "restarts at the next check" if self.restarts else "is stopped")

    @property
    def fault_now(self) -> str | None:
        """"Fault now", marked partial; None when it can't be said."""
        return ("Fault now" + (f" ({self.partial})" if self.partial else "")) if self.on else None

    @property
    def now_words(self) -> str:
        """Happening now or not, as far as the data says: "happening now (1 of 2 points; ...)", "not happening now"
        (ok only) or the not-judged words."""
        if self.persists:  # the one sentence, never a second wording of it
            return self.persists
        if self.on:
            return "happening now" + (f" ({self.partial})" if self.partial else "")
        return "not happening now" if self.ok else (self.words or "not judged")

    def asdict(self) -> dict:
        # its fields are plain values: read directly (dataclasses.asdict deep-copies, a list's cost per finding)
        return {**{k: getattr(self, k) for k in self.__dataclass_fields__}, "clock": self.clock,
                "fault_now": self.fault_now, "now_words": self.now_words}


STALE_CHECK = 2 * CHECK_EVERY  # a fixed finding whose clear check hasn't run for this long is not judged from it


def judgeable(app, f: dict, now: float, checking: bool = False) -> Judgeable:
    """THE one test of whether a finding can be judged from its data right now, as two verdicts (Judgeable: ok, the
    negative one; on, the positive one, with what it is partial on). Every state change (verify, the clear-period
    clock's days and its "ready") and every surface (the list, the finding page, Today and its unit cards, the
    hand-off, the export, the PDF) takes its answer from here, through public()'s "judgeable" field or by calling it;
    none reads data_gap, last_seen, occurring or check_state for this itself. Default-deny: an error, a point it
    can't find, a clear check that hasn't run, or a rule that could not check its unit as of now (unit_health) is
    not judgeable. A finding raised by hand (no rule judges it) is ok: nothing here judges it. A closed one is
    judged as it would be open: closing it is an action, and an action never changes a health claim (#406).
    checking: the hourly clear check itself asks (it reads every reading since the fix, so neither its own staleness
    nor a gap between checks applies)."""
    if f.get("kind") == "manual":
        return Judgeable(True, reason="raised by hand: a person judges it")
    # its own rule must have checked its unit as of now (unit_health, the one definition, #403): a rule that
    # failed, didn't run or ran too long ago is not judged, whatever the finding's state or any action on it. The
    # hourly clear check (checking) asks it too: a clock never runs while the rule doesn't (and clear_check reads
    # the rule's run history for each clear day, unit_health.unjudged)
    from baler.single import unit_health

    try:
        pre = _PRE.get()
        miss = unit_health.finding_missed(app, f, now, pre if pre is not None and pre.get("now") == now else None)
    except Exception:  # default-deny
        log.exception("findings: the rule's run on %s", f.get("id"))
        miss = ("its rule's last run could not be read", None, "finding_not_judged")
    if miss:
        why, at, code = miss
        if f.get("occurring"):  # a stored open fault its rule didn't judge now: never "Fault now" (rule 1)
            # ONE wording for a stored fault that can't be judged now, whatever the cause (#403 integration): as
            # data that stopped says it ("not judged since <time> ..."), so every surface, and Today's ranking and
            # census that key on "Not judged", read it the same
            loc = local(at, site_tz(app, f["site"] or None))
            w = f"not judged since {loc}: {why}" if loc else f"not judged: {why}"
            return Judgeable(False, at, loc, why, w, code=code)
        return Judgeable(False, reason=why, words=f"not judged: {why}", code=code)
    if f.get("state") in CLOSED:
        # an action never changes a health claim (#406): a closed finding's health words are the ones its data
        # gives, as they were before it was closed, never "not happening now" from the closing alone
        f = {**f, "state": "new"}
    tz = site_tz(app, f["site"] or None)
    try:
        # SWAP POINT: today the input is the finding's points' last readings (data_gap); it becomes
        # validity(point, now) over _snap_points(app, f["id"]) once that module is merged.
        # (The live lookup of those points, _point_map in data_gap, moves to point_status at that merge.)
        gap = data_gap(app, f, now)
        on = bool(f.get("occurring")) and (gap is None or (
            gap["points"] < gap["of"] and bool(_on_points(app, f["id"]) - set(gap["stale"]))))
        late = None if gap or checking else _not_checked(f, now)
        unseen = None if gap or late or checking else _unseen_gap(app, f, now)
        partial = _partial(app, f, gap) if gap and on else None
        persists = _persists(app, f, gap, partial, tz) if on and f.get("state") == "fixed" else None
    except Exception:  # default-deny: a failure to read is "not judged", never "judged"
        log.exception("findings: judgeable on %s", f.get("id"))
        return Judgeable(False, reason="its data could not be read", words="not judged: its data could not be read")
    if late:
        at = late[0]
        w = f"not judged: not checked since {local(at, tz)}" if at else "not judged: its clear check says no time"
        return Judgeable(False, at, local(at, tz) if at else None, w[len("not judged: "):], w, on=on,
                         persists=_inside(persists, w))
    if unseen:
        a, b = unseen
        w = (f"not judged from {local(a, tz) if a else 'the clear check'} to {local(b, tz)}: its data stopped after "
             "the clear check said ready")
        return Judgeable(False, a, local(a, tz) if a else None, "its data stopped after the clear check said ready", w,
                         restarts=True, on=on, persists=_inside(persists, w))
    if gap is None:
        return Judgeable(True, on=on, persists=persists)
    reason = ("no points were recorded with it" if not gap["of"] else
              f"{gap['gone']} of the finding's points no longer in the model" if gap.get("gone") else
              f"{gap['points']} {GAP_REASON}")
    return Judgeable(False, gap["since"], gap["since_local"], reason, gap_words(gap), on=on, partial=partial,
                     persists=persists)


def _inside(persists: str | None, detail: str) -> str | None:
    """The PERSISTS sentence with more detail inside its brackets: "...not yet cleared (1 of 2 points; not judged:
    not checked since ...)"."""
    if not persists:
        return None
    return persists[:-1] + f"; {detail})" if persists.endswith(")") else persists + f" ({detail})"


def _persists(app, f: dict, gap: dict | None, partial: str | None, tz: str) -> str | None:
    """A fixed finding whose fault is still on, on a live point (on): it has been on continuously since it was
    marked fixed (a fault that began after the fix reopened it as recurred, A2). One sentence, with the points
    still showing it and what it was judged without: "Marked fixed <time>; fault still showing on AHU-1 heating
    valve, not yet cleared (1 of 2 points; AHU-1 DAT not reporting since ...)". None when no fault open since
    before the fix shows on a live point (one replayed over history after the fix is no recurrence and no
    persisting either: it stays "Fault now", still on)."""
    showing = sorted(_on_points(app, f["id"], f.get("fixed_at") or 0) - set((gap or {}).get("stale") or []))
    if not showing:
        return None
    names = _point_names(app, f, showing)
    said = ", ".join(names[u] for u in showing[:3]) + (f" and {len(showing) - 3} more" if len(showing) > 3 else "")
    return (f"Marked fixed {local(f.get('fixed_at'), tz) or 'earlier'}; fault still showing on {said or 'its points'}, "
            "not yet cleared" + (f" ({partial})" if partial else ""))


def _not_checked(f: dict, now: float) -> tuple | None:
    """(when it last ran,) for a fixed finding the hourly clear check hasn't looked at for STALE_CHECK (since it last
    did, or since the fix), or (None,) for a "ready" that says no time: its stored count and "ready" are not judged,
    and nothing is read to find out. None when the check is current."""
    cs = f.get("check_state") or {}
    if f.get("state") != "fixed" or cs.get("status") == "manual":
        return None
    at = cs.get("checked_at")
    if not at and cs.get("status") == "ready":
        return (None,)
    at = at or f.get("fixed_at") or 0
    return (at,) if now - at > STALE_CHECK else None


def _unseen_gap(app, f: dict, now: float) -> tuple | None:
    """A gap no hourly check saw: for a fixed finding stored "ready", a silence (the clock's own detector,
    _silences) in any of its points' readings since that check. Read only then, and only over checked_at (at most
    STALE_CHECK ago: _not_checked) to now, plus not_reporting_minutes before it to see where a silence began, so the
    list stays fast. None when there is none."""
    cs = f.get("check_state") or {}
    if f.get("state") != "fixed" or cs.get("status") != "ready" or not cs.get("checked_at"):
        return None
    from baler.single import history

    after = cs["checked_at"]
    if now <= after:
        return None
    quiet = settings(app)["not_reporting_minutes"] * 60
    found = []
    with app.pool.connection() as conn:
        for u in _snap_points(app, f["id"]):
            # from not_reporting_minutes before the check: a silence that began before it and ended after it counts
            ts, _v = history.read_arrays(conn, u, int((after - quiet) * 1000), int(now * 1000))
            if not len(ts):
                continue  # none at all: data_gap says so
            found += _silences(ts / 1000.0, after, quiet)
    return max(found, key=lambda x: x[1]) if found else None


def _j_of(f: dict) -> dict:
    """A record's judgeable() answer as public() put it; a record without one is not judged (default-deny)."""
    return f.get("judgeable") or {"ok": False, "on": False, "reason": "not judged", "words": "not judged",
                                  "now_words": "not judged"}


def when_words(f: dict) -> str:
    """#475: since when (or only when it was found), how often and for how long, as every page says it: from the
    one answer (fault_dates.finding, through public()), else the record's first seen."""
    from baler.single import fault_dates

    t = f.get("timeline")
    if not t:
        return f"Since {local(f['first_seen'], f.get('tz') or 'UTC')}, {fault_dates.times(f['occurrences'])}"
    w = t["words"][0].upper() + t["words"][1:]
    out = f"{w}, {fault_dates.times(t['count'])}"
    return out + (f", {fault_dates.hours_text(t['hours'])}" if t.get("hours") is not None else "")


def sentence(f: dict, tz: str, now: float) -> str:
    """F2: what is wrong, since when, how often; trade words, never a rule code. #475: "Found" where only when it
    was found is known; the periods of the same fault before it, when there are any."""
    t = f.get("timeline") or {}
    before = f" Before that: {t['earlier']['words']}." if t.get("earlier") else ""
    j = _j_of(f)
    if j.get("persists"):  # the state word says it, once
        return f"{when_words({**f, 'tz': tz})}.{before}"
    return f"{when_words({**f, 'tz': tz})}; {j.get('now_words') or j['words']}.{before}"


def state_word(f: dict, now: float) -> str:
    """§5.3 for a finding: fault now, fault not now, or its lifecycle state."""
    if f["state"] == "wontfix" and f["kind"] != "manual":
        # #406: closing is an action, never a claim about the equipment: "Won't fix", then what the data says, in
        # the words the finding said open ("Won't fix; not judged since ...", "Won't fix; fault, not now")
        w = state_word({**f, "state": "new"}, now)
        return f"{WORDS['wontfix']}; {w[:1].lower()}{w[1:]}"
    j = _j_of(f)
    nn = f.get("not_now")  # #472: which of the four "not now" it is (fault_dates.not_now), never one phrase for all
    if f["kind"] == "data" and nn and f["state"] != "fixed":
        # #474 review H3: its rule switched off or deleted: nobody checks it, whatever its open alarms say (state 4)
        return nn["words"]
    if f["kind"] == "data" and not (f["state"] == "fixed" and not j["ok"]) and f.get("stuck") is not None:
        # #474: a stuck sensor reports; its value can't be trusted (point_status.stuck, the one answer): never
        # "Not reporting" unless its points really stopped
        if f["stuck"]:
            return "; ".join(x["words"] if len(f["stuck"]) == 1 else f"{x['dis']}: {x['words']}" for x in f["stuck"])
        if f["occurring"]:
            if f.get("stale_now"):
                return "Not reporting"
            if f.get("not_stuck"):  # what holds a value legitimately (M2: a running total): never "Stuck"
                return f"Not stuck: {f['not_stuck'][0]}"
            return "Stuck: not confirmed now"
        return f"Not stuck now (stuck until {local(f['last_seen'], f.get('tz') or 'UTC')})"
    if f["kind"] == "data" and not (f["state"] == "fixed" and not j["ok"]):
        if f["occurring"] and f.get("silent_rule") is False and not f.get("stale_now"):
            # a data rule that is not about reporting (a range check, an edited flatline test): its points
            # report, so never "Not reporting" (#474 review H2, H3)
            return j.get("fault_now") or "Fault now"
        return "Not reporting" if f["occurring"] else "Reporting again"
    if f["state"] == "fixed" and j.get("persists"):  # PERSISTS: one sentence, its detail inside it
        return j["persists"]
    if f["state"] in CLOSED or f["state"] == "fixed":
        base = WORDS[f["state"]]
        cs = f.get("check_state") or {}
        if f["state"] == "fixed" and not j["ok"] and not j.get("on"):
            if cs.get("status") == "not_judged":  # public() puts judgeable()'s answer here
                return f"{base}: not judged since {cs.get('since_local') or 'the fix'} ({cs.get('reason')})"
            return f"{base}: {j['words']} ({j.get('clock') or 'the clear-period clock is stopped'})"
        if f["state"] == "fixed" and j["ok"] and cs.get("status") == "ready":
            return "Ready to confirm"
        if f["state"] == "fixed" and cs.get("status") == "conditions_not_seen":
            return f"{base}: conditions not seen since the fix" + (
                " (clear-period clock restarted)" if cs.get("restarted") else "")
        if f["state"] == "fixed" and cs.get("status") == "still_on":
            return f"{base}: the fault is still on" + (f" ({j['partial']})" if j.get("partial") else "")
        if f["state"] == "fixed" and cs.get("restarted") and cs.get("status") == "waiting":
            return f"{base}: clear-period clock restarted"
        return base
    if f["kind"] == "manual":  # raised by hand: no rule says whether it is happening
        return f"Open ({WORDS[f['state']].lower()})"
    if j.get("on"):  # the positive verdict, marked partial when it is
        return j["fault_now"]
    if nn:
        # it had cleared when found in history: never "Fault now" from that, and said so (as before, when judged)
        return nn["words"] + (f" ({f['from_history']})" if f.get("from_history") and j["ok"] else "")
    if not j["ok"]:
        w = j["words"]
        return w[0].upper() + w[1:]
    if f.get("from_history"):  # it had cleared when found in history: never "Fault now" from that
        return f"Fault, not now ({f['from_history']})"
    return "Fault, not now"


def _prefetch(app, fs: list[dict], now: float) -> dict:
    """What judgeable() and a finding's state words read, for a whole list at once (#472 review H4): each finding's
    points (_snap_points), the ones with a fault open on them (_on_points), those points' last readings, every
    rule as of now (unit_health.rules), each unit's points and the site zones. A fixed number of queries for any
    number of findings; the functions that read one finding at a time take their answer from here while it is set
    (_batch)."""
    from baler.single import fault_dates, unit_health

    fids = sorted({f["id"] for f in fs if f.get("id")})
    snap: dict = {fid: [] for fid in fids}
    on: dict = {}
    last: dict = {}
    with app.pool.connection() as conn:
        for i in range(0, len(fids), 500):
            part = fids[i:i + 500]
            for fid, u in conn.execute(f"SELECT DISTINCT finding_id, point_uri FROM finding_occurrences WHERE "
                                       f"finding_id IN ({','.join('?' * len(part))}) ORDER BY finding_id, point_uri",
                                       part):
                snap[fid].append(u)
            for fid, u in conn.execute(f"SELECT DISTINCT o.finding_id, o.point_uri FROM finding_occurrences o JOIN "
                                       f"alarms a ON a.id = o.alarm_id WHERE o.finding_id IN "
                                       f"({','.join('?' * len(part))}) AND a.cleared_at IS NULL AND o.ended IS NULL",
                                       part):
                on.setdefault(fid, set()).add(u)
        bare = [fid for fid in fids if not snap[fid]]  # one from before occurrences were kept: its first snapshot
        for i in range(0, len(bare), 500):
            part = bare[i:i + 500]
            for fid, ev in conn.execute(
                    "SELECT finding_id, evidence FROM finding_snapshots WHERE id IN (SELECT min(id) FROM "
                    f"finding_snapshots WHERE finding_id IN ({','.join('?' * len(part))}) GROUP BY finding_id)", part):
                snap[fid] = json.loads(ev).get("flagged") or []
        uris = sorted({u for ps in snap.values() for u in ps})
        for i in range(0, len(uris), 500):
            part = uris[i:i + 500]
            for uri, ms in conn.execute(f"SELECT uri, last_ts FROM points WHERE uri IN ({','.join('?' * len(part))})",
                                        part):
                last[uri] = ms / 1000 if ms is not None else None
    names = {u: _dis(r) for u, r in _records(app, uris).items() if _dis(r)}  # #481: their names, in one read
    by_key: dict = {}
    for r in unit_health.rules(app, now):
        by_key.setdefault(r.key, []).append(r)
    return {"now": now, "snap": snap, "on": on, "last": last, "names": names, "rules": by_key, "tz": {},
            "eq": {e: set(ps) for e, ps in fault_dates._by_equip(app).items()}}


class _batch:
    """While set, judgeable() and the state words read what _prefetch read for these findings, not one at a time."""

    def __init__(self, app, fs: list[dict], now: float):
        self.pre = _prefetch(app, fs, now)

    def __enter__(self):
        self.tok = _PRE.set(self.pre)
        return self.pre

    def __exit__(self, *exc):
        _PRE.reset(self.tok)


def _data_of(app, f: dict, now: float) -> None:
    """#474: a data item's points as they are now. A "Sensor flatlined" finding (a copy of that rule as shipped,
    switched on: point_status.stuck_rules) gets "stuck": its points stuck now, as point_status.stuck says it (the
    one answer). Every data item with a rule of its own gets "stale_now": whether any of its points stopped
    reporting, so it is called "Not reporting" only when one did (a copy of the flatline test a person edited is
    an ordinary alarm: a point that reports is never "Not reporting")."""
    from baler.single import point_status, unit_health

    pre = _PRE.get()
    if pre is not None and pre.get("now") == now:
        mine = pre["rules"].get(f["rule_id"], [])
        if "stuck" not in pre:
            pre["stuck"] = point_status.stuck(app)
        st = pre["stuck"]
    else:
        mine = [r for r in unit_health.rules(app, now) if r.key == f["rule_id"]]
        st = None
    f["silent_rule"] = any(r.pack_rule == point_status.RULE for r in mine)  # "Sensor not reporting": what it says
    pts = _snap_points(app, f["id"])
    if any(point_status.is_flat_check(r) and not r.off for r in mine):
        st = point_status.stuck(app) if st is None else st
        f["stuck"] = [{**st[u], "point": u} for u in pts if u in st]
        if pre is not None and "not_stuck" not in pre:
            pre["not_stuck"] = point_status.not_stuck(app)
        nots = pre["not_stuck"] if pre is not None else point_status.not_stuck(app)
        f["not_stuck"] = [nots[u] for u in pts if u in nots] if pts and all(u in nots for u in pts) else []
    if f.get("occurring"):
        limit = now - settings(app)["not_reporting_minutes"] * 60
        if pre is not None and f["id"] in pre["snap"]:
            last = {u: pre["last"].get(u) for u in pts}
        else:
            with app.pool.connection() as conn:
                last = {u: ms / 1000 if ms is not None else None for u, ms in conn.execute(
                    f"SELECT uri, last_ts FROM points WHERE uri IN ({','.join('?' * len(pts))})", pts)} if pts else {}
        f["stale_now"] = any(last.get(u) is None or last[u] < limit for u in pts)


def public(app, f: dict, claims: dict | None, now: float | None = None, full: bool = False,
           with_duration: bool = True, timeline: dict | None = None, not_now_facts: dict | None = None,
           tune: bool = True) -> dict:
    """`timeline`: fault_dates' answer for it, read for a whole list at once (listing); `not_now_facts`: what
    fault_dates.not_now decides from, read for the same list (#472). `tune` False: no tuning link (#636: an export
    never shows one)."""
    from baler.single import fault_dates

    now = now or time.time()
    if "withheld" not in f:  # #408: a row not already through withhold() (a list's are): this one, here
        f = withhold(app, [dict(f)])[0]
    tz = site_tz(app, f["site"] or None)
    j = judgeable(app, f, now)
    # #475: its start, periods, count and hours, as every page says them (the earlier periods: its own page)
    tl = timeline or fault_dates.finding(app, f, now, full=full)
    pre = _PRE.get()
    past = (pre["past"] if pre is not None and "past" in pre and f["id"] in pre["snap"]
            else _from_history(app, [f["id"]])).get(f["id"])
    f = _now_state(app, f, j, tl, not_now_facts, tz, past, now)
    if past:  # how far back a fault found in stored history can be: one that cleared longer ago is not read
        f["history_days"] = settings(app)["new_since_days"]
    late = _on_after_fix(app, f)
    f["history_after_fix"] = late[2] if late else None
    out = {**f, "ref": f"F-{f['number']}", "site_ref": f"{site_short(app, f['site'])} F-{f['number']}".strip(),
           "site_dis": site_name(app, f["site"]),  # #405: each row names its site
           "state_word": state_word(f, now), "state_name": WORDS[f["state"]],
           "start": tl["start"], "start_known": tl["start_known"], "start_words": tl["words"],
           "sentence": sentence(f, tz, now), "tz": tz, "snoozed": bool(f["snooze_until"] and f["snooze_until"] > now),
           "overdue": bool(f["due_at"] and f["due_at"] < now and f["state"] in OPEN),
           "first_seen_local": local(f["first_seen"], tz), "last_seen_local": local(f["last_seen"], tz),
           "due_local": local(f["due_at"], tz), "snooze_local": local(f["snooze_until"], tz),
           "can_verify": f["state"] == "fixed" and j.ok and (f.get("check_state") or {}).get("status") in
           ("ready", "manual"),
           "at_fault": at_fault(app, f),  # #481: the point at fault by name
           "wontfix_words": wontfix_words(f),  # #482: why it was closed as won't fix
           "duplicate_of": _ref_of(app, f["duplicate_of"], claims) if f.get("duplicate_of") else None,  # #406
           # #408: its rule is withheld on its unit, marked clinical since: no advice, no cost (the lists leave it out)
           "withheld": f["withheld"],
           # #483: the last repair reported, both its texts labelled
           "repair": {"by": f["correction"].get("by"), "at_local": local(f["correction"].get("at"), tz),
                      "says": repair_says(f["correction"])} if f.get("correction") else None}
    return _public_rest(app, f, claims, now, full, with_duration, out, tl, tz, tune)


def withheld_gate(app):
    """#408: THE one decision on "is this stored finding withheld": a function (a finding, or any dict with its
    kind, rule_id, subject and site) -> the words it says (WITHHELD and the reason), or None. One per list or request
    (clinical.Gate: every rule read once). Every reader of stored findings goes through it, here or by withhold()
    (tests/test_single_clinical_readers.py finds every reader and fails on one that doesn't); it carries the gate
    itself as .gate, for the clinical advice (withhold)."""
    from baler.single import clinical

    g = clinical.withheld_gate(app)

    def words(f: dict) -> str | None:
        if f.get("kind") == "manual":  # raised by hand: no rule to withhold
            return None
        why = g(f.get("rule_id"), f.get("subject"), f.get("site"))
        return f"{WITHHELD}: {why}" if why else None
    words.gate = g
    return words


def withhold(app, fs: list[dict], gate=None) -> list[dict]:
    """#408: each stored finding in `fs` (rows as _row gives them), in place, through withheld_gate (one for all of
    them, or `gate`): "withheld" its words or None. A withheld one keeps its record and history, and loses its
    advice and its cost: no action, no measure (the yearly figures people entered). One whose rule still judges a
    unit serving clinical rooms, but whose ordinary advice touches air, hours, setpoints or tuning, says the
    clinical wording instead (clinical.CLINICAL_ACTIONS). Returns fs."""
    gate = gate or withheld_gate(app)
    for f in fs:
        w = gate(f)
        f["withheld"] = w
        if w:
            f["action"], f["measure"] = None, None
        elif f.get("kind") != "manual":
            said = gate.gate.advice(f.get("rule_id"), f.get("subject"), f.get("site"))
            if said:
                f["action"] = said
    return fs


WITHHELD = "Withheld: its unit is now marked as serving clinical rooms, so this rule gives it no advice and no cost"
HIDDEN_REF = "a finding you cannot open"  # #406: a duplicate's other finding, outside what the caller may see


def _ref_of(app, fid: int, claims: dict | None = None) -> dict | None:
    """#406: another finding as a link names it: {id, ref, site_ref}; one the caller may not see (`claims`, as
    _duplicates filters) is named only as HIDDEN_REF, with no id or number."""
    from baler.single import access

    with app.pool.connection() as conn:
        r = conn.execute(f"SELECT {', '.join(COLS)} FROM findings WHERE id = ?", (fid,)).fetchone()
    if r is None:
        return None
    g = _row(r)
    if claims and not visible(access.scope(app, claims), g):
        return {"id": None, "ref": HIDDEN_REF, "site_ref": HIDDEN_REF}
    return {"id": g["id"], "ref": f"F-{g['number']}", "site_ref": f"{site_short(app, g['site'])} F-{g['number']}".strip()}


def _since_sent(hist: list[dict], sent: dict) -> str | None:
    """#626: what became of the last hand-off after it: its link withdrawn, or the finding assigned again (the last
    of these), in words with when; None while it stands."""
    lid = (sent.get("detail") or {}).get("link")
    said = None
    for e in hist[hist.index(sent) + 1:]:
        d = e.get("detail") if isinstance(e.get("detail"), dict) else {}
        if e["action"] == "link withdrawn" and (d.get("links") or (lid and d.get("link") == lid)):
            said = f"its link was withdrawn ({e['at_local']})"
        elif e["action"] == "assigned":
            said = f"assigned again ({e['at_local']})"
    return said


def _dup_seen(app, e: dict, claims: dict | None) -> dict:
    """#626: a won't-fix history line names the finding it duplicated only as _ref_of names it to the caller."""
    dup = (e.get("detail") or {}).get("duplicate_of") if isinstance(e.get("detail"), dict) else None
    if not claims or not isinstance(dup, dict) or not dup.get("id"):
        return e
    seen = _ref_of(app, dup["id"], claims) or {"id": None, "ref": HIDDEN_REF}
    det = {**e["detail"], "duplicate_of": {"id": seen["id"], "ref": seen["ref"]}}
    return {**e, "detail": det, "says": _says(e["action"], e.get("note"), det)}


def _duplicates(app, f: dict, claims: dict | None) -> list[dict]:
    """#406: the findings closed as won't fix because they duplicate this one, that the caller may see."""
    from baler.single import access

    with app.pool.connection() as conn:
        rows = [_row(r) for r in conn.execute(f"SELECT {', '.join(COLS)} FROM findings WHERE duplicate_of = ? AND "
                                              "state = 'wontfix' ORDER BY number", (f["id"],))]
    sc = access.scope(app, claims) if claims else None
    return [{"id": g["id"], "ref": f"F-{g['number']}", "title": g["title"]} for g in rows if sc is None or visible(sc, g)]


def _from_history(app, fids: list[int]) -> dict[int, str]:
    """{finding id: the words its "created" event says it was found with in stored history} (HISTORY, or a rule
    pack's replay: REPLAYED); a finding not found in history is not in it."""
    out: dict[int, str] = {}
    with app.pool.connection() as conn:
        for i in range(0, len(fids), 500):
            part = fids[i:i + 500]
            for fid, note in conn.execute(
                    f"SELECT finding_id, note FROM finding_events WHERE finding_id IN ({','.join('?' * len(part))}) "
                    "AND action = 'created' AND json_valid(detail) AND json_extract(detail, '$.from_history')", part):
                out[fid] = SAID_BEFORE.get(note, note) or HISTORY
    return out


def _now_state(app, f: dict, j, tl: dict, not_now_facts: dict | None, tz: str, past: str | None,
               now: float) -> dict:
    """The finding with what its state word is decided from (state_word): judgeable()'s answer, found in history,
    its clear check as the data says it now, which of the four "not now" it is (#472) and, for a data item, its
    stuck points (#474). One function: public() and states() (a page that says only the state) both take it."""
    from baler.single import fault_dates

    f = {**f, "judgeable": j.asdict(), "from_history": past}
    if f["state"] == "fixed" and j.persists:  # the fault still on since the fix: the clock is not running
        f["check_state"] = {**(f.get("check_state") or {}), "status": "still_on", "days_clear": 0,
                            "reason": j.persists}
    elif f["state"] == "fixed" and not j.ok and (f.get("check_state") or {}).get("status") != "manual":
        # the stored clear check is hourly; data that stopped since wins over its "ready" or "waiting", everywhere
        f["check_state"] = {**(f.get("check_state") or {}), "status": "not_judged", "since": j.since,
                            "since_local": j.since_local,
                            "reason": f"{j.reason}: {j.clock}"}
    elif f["state"] == "fixed" and (f.get("check_state") or {}).get("status") == "not_judged":
        # judgeable() says its data is back since the hourly check stored "not judged": never "stopped" any more
        f["check_state"] = {**f["check_state"], "status": "waiting", "days_clear": 0,
                            "reason": "its data is back: the clear-period clock restarts from 0 at the next check"}
    f["timeline"] = {k: v for k, v in tl.items() if k not in ("tz", "periods")}
    # #472: a fault not on now is one of four things (stopped, unit off, cannot be checked, rule changed), decided
    # once (fault_dates.not_now) and said in those words everywhere its now_words and state word go
    if not_now_facts is None:
        not_now_facts = fault_dates.not_now_facts(app, [f], now, {f["id"]: tl})
    nn = fault_dates.not_now(f, f["judgeable"], tl, not_now_facts, tz)
    f["not_now"] = nn
    f["tz"] = tz
    if f["kind"] == "data" and f.get("rule_id") and f["rule_id"] != NOT_REPORTING:
        _data_of(app, f, now)
    if nn and not j.persists:
        f["judgeable"] = {**f["judgeable"], "now_words": nn["words"][:1].lower() + nn["words"][1:]}
    return f


def states(app, fids: list[int], now: float | None = None) -> dict[int, dict]:
    """{id: {id, number, site, state_word, not_now, judgeable}} for these findings: what a page that says only a
    finding's state beside something else says (#472: the Alarms list), in the same words its own page says
    (state_word over _now_state, as public() does), read for all of them in a few queries: their rows, their
    ends (fault_dates.timelines without hours), not_now_facts, found-in-history and what judgeable() reads
    (_prefetch): the number of queries does not grow with the number of findings (#472 review H4). Each answer
    also has "ref", "site_ref" and "end" (fault_dates' end of its latest period): all fault history's rows need."""
    from baler.single import fault_dates

    now = now or time.time()
    fids = sorted(set(fids))
    if not fids:
        return {}
    rows = []
    with app.pool.connection() as conn:
        for i in range(0, len(fids), 500):
            part = fids[i:i + 500]
            rows += conn.execute(f"SELECT {', '.join(COLS)} FROM findings WHERE id IN ({','.join('?' * len(part))})",
                                 part).fetchall()
    fs = [_row(r) for r in rows]
    out = {}
    shorts = {s: site_short(app, s) for s in {f["site"] for f in fs}}
    with _batch(app, fs, now):
        tls = fault_dates.timelines(app, fs, now, hours=False)
        facts = fault_dates.not_now_facts(app, fs, now, tls)
        past = _from_history(app, fids)
        for f in fs:
            tz = site_tz(app, f["site"] or None)
            g = _now_state(app, f, judgeable(app, f, now), tls[f["id"]], facts, tz, past.get(f["id"]), now)
            out[f["id"]] = {"id": f["id"], "number": f["number"], "site": f["site"], "ref": f"F-{f['number']}",
                            "site_ref": f"{shorts[f['site']]} F-{f['number']}".strip(),
                            "state_word": state_word(g, now), "not_now": g["not_now"], "judgeable": g["judgeable"],
                            "end": fault_dates._end(f, tls[f["id"]]), "occurring": f["occurring"]}
    return out


def _public_rest(app, f: dict, claims: dict | None, now: float, full: bool, with_duration: bool, out: dict,
                 tl: dict, tz: str, tune: bool = True) -> dict:
    """public()'s cost, measure and, with `full`, its own page's snapshots, periods, chart and history."""
    from baler.single import fault_dates

    # the cost and judgement of its window: its creation's, or (#396) the newest one stored when a period found in
    # stored history moved its first seen earlier or showed one it holds longer
    with app.pool.connection() as conn:  # only the two fields, not the samples
        first = conn.execute("SELECT CASE WHEN json_valid(evidence) THEN json_extract(evidence, '$.cost') END, "
                             "CASE WHEN json_valid(evidence) THEN json_extract(evidence, '$.sufficiency.outcome') "
                             "ELSE 'not judged: its evidence no longer reads' END "
                             "FROM finding_snapshots WHERE finding_id = ? ORDER BY kind = 'history' DESC, CASE WHEN kind = "
                             "'history' THEN -id ELSE id END LIMIT 1", (f["id"],)).fetchone()
    if first:
        out["cost"] = json.loads(first[0]) if first[0] else None
        out["judged"] = first[1]
    if f.get("withheld"):  # #408: no cost presented, not even the one it was raised with
        out["cost"] = None
    m = f.get("measure") or {}
    if m.get("annual_cost") and m.get("implementation_cost") is not None:
        out["payback_years"] = round(m["implementation_cost"] / m["annual_cost"], 2) if m["annual_cost"] else None
    if full:
        snaps = snapshots(app, f["id"], withheld=f.get("withheld"))
        if (claims or {}).get("role") == "viewer":  # QA A4: a viewer sees what a rule looks for, not its code
            for s in snaps:
                s["rule"] = {k: v for k, v in (s.get("rule") or {}).items() if k not in ("code", "definition")}
        # #470: which frozen chart shows its most recent fault period; none: one drawn now beside them (never frozen)
        for s in snaps:
            s["covers_latest"] = fault_dates.covers(s.get("window"), tl["latest"], now)
        out["snapshots"] = snaps
        out["periods"] = [{**p, "evidence_link": _evidence_link(app, f, p, tz)} for p in tl["periods"]]
        ev = [s for s in snaps if s["kind"] in CHART_OF["Evidence"]]
        out["live_chart"] = live_chart(app, f, tl["latest"], now) if tl["latest"] and not any(
            s["covers_latest"] for s in ev) else None
        out["unlinked_evidence"] = [{k: x[k] for k in ("id", "kind", "at", "who", "checksum", "unlinked", "intact")}
                                    for x in snapshots(app, f["id"], with_series=False, unlinked=True,
                                                      withheld=f.get("withheld"))]
        out["history"] = [_dup_seen(app, {**e, "at_local": local(e["at"], tz)}, claims) for e in history(app, f["id"])]
        sent = [e for e in out["history"] if e["action"] == "sent"]
        # #479: what the last hand-off's email did, in one line with its person ("emailed to ..." only if accepted)
        out["handoff"] = {**delivery(sent[-1]["detail"]), "words": sent_words(sent[-1]["detail"]),
                          "at_local": sent[-1]["at_local"], "by": sent[-1]["who"],
                          "since": _since_sent(out["history"], sent[-1])} if sent else None
        out["duplicates"] = _duplicates(app, f, claims)  # #406: the other side of "duplicate of"
        out["wontfix_reasons"] = list(WONTFIX_REASONS)  # what the Won't fix dialog offers
        out["link_claims"] = link_claims(app, f, tz)  # #531: answers from a link awaiting confirmation
        out["alarm_mutes"] = alarm_mutes(app, f["id"], now, tz)  # #469: a mute on its alarms, said on it
        out["unit_facts"] = unit_facts(app, f)  # #532: where the unit is and what it is, or "not recorded"
        out["tune"] = tune_link(app, f, claims) if tune and not f.get("withheld") else None  # #572: where its rule is tuned for its site (an admin's)
        if with_duration:
            out["duration"] = duration(app, f, now)
    return out


def live_chart(app, f: dict, period: dict, now: float) -> dict:
    """#470: a chart of a fault period drawn NOW from the stored readings, beside evidence frozen over another
    window: never frozen, never stored, no checksum, and said so (drawn_at). The same points and shading as a
    snapshot's chart; where none of the flagged points has a reading left for the period, the words and no chart."""
    from baler.single import fault_dates

    tz = site_tz(app, f["site"] or None)
    a, b = fault_dates.chart_window(period["start"], period["end"], now)
    series, faults_in = chart_series(app, f, _snap_points(app, f["id"]), a, b)
    gone = _no_readings(series, a, b, tz)
    return _finite({
        "drawn_at": now, "drawn_at_local": local(now, tz), "frozen": False, "tz": tz,
        "says": f"drawn {local(now, tz)} from the stored readings: not the frozen evidence",
        "window": {"start": a, "end": b, "start_local": local(a, tz), "end_local": local(b, tz)},
        "period": {**{k: period[k] for k in ("start", "end", "start_known")}, "start_local": local(period["start"], tz),
                   "end_local": local(period["end"], tz), "words": fault_dates.words(period["start"],
                                                                                    period["start_known"], tz)},
        "series": [] if gone else series, "faults": faults_in, **({"no_readings": gone} if gone else {})})


def chart_for(app, f: dict, now: float) -> tuple[dict | None, bool]:
    """The chart a person outside is shown (the repair page, the email): the newest frozen creation or recurrence
    snapshot when it shows the most recent fault period, else one drawn now over that period (#470: frozen False,
    said so). (None, True): nothing to draw."""
    from baler.single import fault_dates

    snaps = snapshots(app, f["id"], withheld=f.get("withheld", _ASK))
    snap = next((s for s in reversed(snaps) if s["kind"] in ("creation", "recurrence")), snaps[0] if snaps else None)
    latest = latest_period(app, f, now)
    if latest is None or (snap and fault_dates.covers(snap.get("window"), latest, now)):
        return snap, True
    return live_chart(app, f, latest, now), False


def _evidence_link(app, f: dict, p: dict, tz: str) -> str | None:
    """The Alarms page's fault history over a period's days, with its evidence opened (#alarms/evidence)."""
    from urllib.parse import urlencode

    rule = all_rules(app).get(f.get("rule_id") or "") or {}
    if not rule.get("name"):
        return None
    a = datetime.fromtimestamp(p["start"], ZoneInfo(tz)).date()
    b = datetime.fromtimestamp(p["end"] if p["end"] is not None else time.time(), ZoneInfo(tz)).date()
    return "#alarms/evidence?" + urlencode({"rule": rule["name"], "equip": f.get("equip_dis") or "",
                                            "range": f"{a.isoformat()}..{b.isoformat()}"})


def duration(app, f: dict, now: float) -> dict:
    """F8: hours in fault over the hours judged since first seen, and events."""
    from baler.single import faults

    if not f.get("rule_id") or f["kind"] == "manual" or f["rule_id"] == NOT_REPORTING:
        return {"events": f["occurrences"], "now": f["occurring"]}
    pts = _snap_points(app, f["id"])
    rows = _alarm_rows(app, f["rule_id"], pts, f["first_seen"], now)
    got = faults.summarize(app, [r[:5] for r in rows], f["first_seen"], now, {f["rule_id"]: {}}) if rows else {"rows": []}
    hours = sum(r["hours"] for r in got["rows"])
    span = (now - f["first_seen"]) / 3600
    return {"events": f["occurrences"], "now": f["occurring"], "hours_in_fault": round(hours, 2),
            "hours_since_first_seen": round(span, 2), "share": round(hours / span, 3) if span > 0 else None}


IDS_MAX = 2000  # GET /findings?ids=: as many as one page holds (limit's most)


def listing(app, sc, site: str | None = None, state: str = "open", now: float | None = None, limit: int | None = None,
            offset: int = 0, closed_since: float | None = None, kind: str | None = None,
            costed: bool = True, rule_id: str | None = None, outcome: str | None = None,
            raised: tuple | None = None, ids: list[int] | None = None, reason: str | None = None,
            withheld: bool = False) -> list[dict]:
    """The findings a caller may see. ids: only these (#420: the ones Today held back), inside the same scope. closed_since: the open ones, and only the closed ones changed since then.
    kind: "data" (the System line's data and connection items) or "building" (every other). costed False: a
    reader that never shows a cost (a unit's state) is not given one (#478: "cost" is then the frozen one).
    rule_id, outcome (OUTCOMES) and raised (from, to: when it was raised): the ones a rule's count is of (#534).
    reason: only those closed as won't fix for it, as wontfix_words says it (#626: every one, not a page's).
    withheld: also the findings withheld on clinical units (withhold: no advice, no cost, "withheld" says so), for an
    export, which is a record; every other list leaves them out."""
    now = now or time.time()
    where, args = [], []
    if rule_id:
        where.append("rule_id = ?")
        args.append(rule_id)
    if outcome:
        if outcome not in OUTCOMES:
            raise FindingError("outcome is one of " + ", ".join(OUTCOMES))
        where.append(f"{_OUTCOME} = ?")
        args += [FALSE_FINDING, outcome]
    if raised:
        where.append("created_at >= ? AND created_at < ?")
        args += [float(raised[0]), float(raised[1])]
    if reason:
        where.append("state = 'wontfix' AND (wontfix_reason = ? OR (? AND wontfix_reason IS NULL))")
        args += [reason, int(reason == NO_REASON)]
    if ids is not None:
        where.append(f"id IN ({','.join('?' * len(ids))})" if ids else "0")
        args += [int(i) for i in ids]
    if kind == "data":
        where.append("kind = 'data'")
    elif kind == "building":
        where.append("kind != 'data'")
    elif kind:
        raise FindingError("kind is data or building")
    if state == "open":
        where.append("state NOT IN ('verified', 'wontfix')")
    elif state == "closed":
        where.append("state IN ('verified', 'wontfix')")
    elif state != "all":
        raise FindingError("state is open, closed or all")
    if closed_since is not None:
        where.append("(state NOT IN ('verified', 'wontfix') OR updated_at > ?)")
        args.append(closed_since)
    from baler.single import access

    if site:
        where.append("site = ?")
        args.append(access.to_uri(site))
    if access.limited(sc):  # in the query, so a page is a page of what the caller may see
        where.append(f"site IN ({','.join('?' * len(sc.sites))})" if sc.sites else "0")
        args += list(sc.sites)
    args += [int(limit), int(offset or 0)] if limit is not None else [-1, 0]  # -1: no limit
    with app.pool.connection() as conn:
        rows = conn.execute(f"SELECT {', '.join(COLS)} FROM findings {'WHERE ' + ' AND '.join(where) if where else ''} "
                            "ORDER BY site, number LIMIT ? OFFSET ?", args).fetchall()
    from baler.single import fault_dates

    # #408: raised before its unit was marked clinical: kept, not listed (an export, `withheld`: listed, said so)
    fs = [f for f in withhold(app, [f for f in (_row(r) for r in rows) if visible(sc, f)]) if withheld or not f["withheld"]]
    with _batch(app, fs, now) as pre:  # what judgeable() and the state words read, for all of them (H4)
        tls = fault_dates.timelines(app, fs, now)  # every finding's start, count and hours in a few queries (#475)
        facts = fault_dates.not_now_facts(app, fs, now, tls)  # and what "not now" means for each (#472), likewise
        pre["past"] = _from_history(app, [f["id"] for f in fs])
        outs = [public(app, f, None, now, timeline=tls.get(f["id"]), not_now_facts=facts) for f in fs]
        # #478: each one's cost, its whole fault's with its period, priced for the whole list at once (costs())
        return with_costs(app, outs, now) if costed else outs


def by_rule(app, sc, since: float, until: float) -> dict:
    """#534: per rule and site, the findings it raised from `since` to `until` and how they ended (OUTCOMES), of the
    findings the caller may see (visible): {rule_id: [{site, site_dis, raised, confirmed, false, other, open}]}.
    One read for every rule."""
    from baler.single import access

    where, args = ["rule_id IS NOT NULL", "created_at >= ?", "created_at < ?"], [FALSE_FINDING, since, until]
    if access.limited(sc):
        where.append(f"site IN ({','.join('?' * len(sc.sites))})" if sc.sites else "0")
        args += list(sc.sites)
    with app.pool.connection() as conn:
        rows = conn.execute(f"SELECT rule_id, site, subject, kind, {_OUTCOME} FROM findings WHERE {' AND '.join(where)}",
                            args).fetchall()
    names = {x["uri"]: x["dis"] for x in access.all_sites(app)}
    out: dict = {}
    gate = withheld_gate(app)
    for rid, site, subject, kind, end in rows:
        if not visible(sc, {"site": site, "subject": subject}):
            continue
        n = out.setdefault(rid, {}).setdefault(site, {"site": site, "site_dis": names.get(site) or site or "no site",
                                                      "raised": 0, **dict.fromkeys(OUTCOMES, 0), "withheld": 0})
        if gate({"rule_id": rid, "site": site, "subject": subject, "kind": kind}):  # #408: as the list, left out;
            n["withheld"] += 1                                                       # counted here, never silently
            continue
        n["raised"] += 1
        n[end] += 1
    return {rid: sorted(by.values(), key=lambda x: x["site_dis"]) for rid, by in out.items()}


# ------------------------------------------------------------------ a unit's past faults and repairs (#533)

UNIT_NOTES = ("note added", "proposed", "won't fix")  # besides its repairs, the lines of a finding a unit's page lists


def _fault_days(periods: list[dict], tz: str, now: float) -> tuple[int, int]:
    """(the days a fault was on, the most of them in a row), each a calendar day at the site it touched."""
    zone, days = ZoneInfo(tz), set()
    for p in periods:
        a = p["start"]
        b = max(a, (p["end"] if p["end"] is not None else now) - 1)
        d0, d1 = datetime.fromtimestamp(a, zone).date(), datetime.fromtimestamp(b, zone).date()
        d0 = max(d0, d1 - timedelta(days=3660))  # ten years at most of one period
        days.update(d0 + timedelta(days=i) for i in range((d1 - d0).days + 1))
    best = run = 0
    prev = None
    for d in sorted(days):
        run = run + 1 if prev is not None and (d - prev).days == 1 else 1
        best, prev = max(best, run), d
    return len(days), best


def _repair_held(f: dict, later: list[dict], tz: str) -> tuple[bool | None, str]:
    """Whether a repair held, from its finding's history after it: (True, False or None, in words)."""
    confirmed = None
    for e in later:
        what = e["action"]
        if what == "recurred":
            return False, f"Came back {local(e['at'], tz)}" + (f", after it was confirmed {local(confirmed, tz)}"
                                                                 if confirmed else "")
        if what == "verified":
            confirmed = confirmed or e["at"]
        if what == "reported fixed":  # a later repair: this one's story ends there
            break
    if confirmed:
        return True, f"Held: confirmed {local(confirmed, tz)}"
    return None, "Not confirmed yet" if f["state"] == "fixed" else "Not known"


def unit_past(app, sc, equip: str, now: float | None = None) -> dict:
    """#533: a unit's past faults and repairs, newest first, from what its findings store: each fault period, each
    repair with what was found and done and whether it held, the notes left on them; and per fault, how often it
    came and the most days in a row it was on. Only the findings the caller may see (visible), the unit only if
    the caller may see it (another site's reads as missing). A fixed number of queries, whatever the count."""
    from baler.single import access, fault_dates

    now = now or time.time()
    uri = access.to_uri(equip)
    if access.limited(sc) and not sc.allows(uri):
        raise FindingError(f"no such equipment: {equip}", 404)
    rec = _records(app, [uri]).get(uri)
    with app.pool.connection() as conn:
        rows = conn.execute(f"SELECT {', '.join(COLS)} FROM findings WHERE subject = ? ORDER BY id", (uri,)).fetchall()
    fs = withhold(app, [f for f in (_row(r) for r in rows) if visible(sc, f)])
    if rec is None and not fs:
        raise FindingError(f"no such equipment: {equip}", 404)
    left_out = [f for f in fs if f["withheld"]]  # #408: as the list, left out; how many is said
    fs = [f for f in fs if not f["withheld"]]
    site = _ref_uri((rec or {}).get("siteRef")) or (fs[-1]["site"] if fs else None)
    tz = site_tz(app, site)
    tls = fault_dates.timelines(app, fs, now, hours=True)
    said = states(app, [f["id"] for f in fs], now)
    hist = histories(app, [f["id"] for f in fs])
    faults, entries = [], []
    for f in fs:
        tl, ref = tls.get(f["id"]) or {}, f"F-{f['number']}"
        mine = {"finding": f["id"], "ref": ref, "title": f["title"]}
        periods = tl.get("periods") or []
        for p in periods:
            entries.append({**mine, "kind": "fault", "at": p["start"], "end": p["end"], "on": p["on"],
                            "words": p["words"], "end_local": p["end_local"], "hours": p.get("hours")})
        if not periods:  # raised by hand, or from before its periods were kept: when it was first seen
            entries.append({**mine, "kind": "fault", "at": f["first_seen"], "on": f["occurring"],
                            "end": None if f["occurring"] else f["last_seen"], "words": tl.get("words"),
                            "end_local": None if f["occurring"] else local(f["last_seen"], tz), "hours": None})
        count = tl.get("count") or max(f["occurrences"], 1)
        days, run = _fault_days(periods, tz, now) if periods else (None, None)
        words = fault_dates.times(count) + (f", {fault_dates.hours_text(tl['hours'])}" if tl.get("hours") else "")
        if days:
            words += f"; on {days} day{'' if days == 1 else 's'}, at most {run} in a row"
        last = max([e["end"] if e["end"] is not None else now for e in entries if e["finding"] == f["id"]])
        faults.append({**mine, "state_word": said[f["id"]]["state_word"], "count": count, "hours": tl.get("hours"),
                       "days": days, "days_in_a_row": run, "repeat": count > 1, "words": words, "last": last,
                       "last_local": local(last, tz)})
        ev = hist.get(f["id"], [])
        for x, e in enumerate(ev):
            what = e["action"]
            if what == "reported fixed":
                held, held_words = _repair_held(f, ev[x + 1:], tz)
                entries.append({**mine, "kind": "repair", "at": e["at"], "by": (e["detail"] or {}).get("by") or e["who"],
                                "says": e["says"], "held": held, "held_words": held_words})
            elif what in UNIT_NOTES:
                entries.append({**mine, "kind": "note", "at": e["at"], "by": e["who"], "what": e["what"],
                                "note": e["note"], "says": e["says"]})
    for e in entries:
        e["at_local"] = local(e["at"], tz)
    entries.sort(key=lambda e: (-e["at"], e["kind"]))
    faults.sort(key=lambda x: -x["last"])
    return {"equip": uri, "dis": _dis(rec, fs[-1]["equip_dis"] if fs else uri), "site": site, "tz": tz,
            "unit_facts": unit_facts(app, {"subject": uri, "site": site}), "faults": faults, "entries": entries,
            "withheld": {"count": len(left_out), "says": f"{len(left_out)} finding{'s' if len(left_out) != 1 else ''} "
                         "from rules withheld on this unit, as it serves clinical rooms, left out: they give it no "
                         "advice and no cost"} if left_out else None}


# ------------------------------------------------------------------ routes

_LAST_TICK: dict = {}


def tick(app, every: float = 60.0) -> None:
    """From the jobs loop: sync at most once a minute."""
    now = time.time()
    if now - _LAST_TICK.get(id(app), 0) < every:
        return
    _LAST_TICK[id(app)] = now
    sync(app, now)


def register(app) -> None:
    from baler.single import access
    from baler.single.app import json_body, require, send_json

    def found(h, claims, fid) -> dict | None:
        f = load(app, fid)
        if f is None or not visible(access.scope(app, claims), f):
            send_json(h, 404, {"error": "no such finding"})
            return None
        return f

    @app.route("GET", "/findings")
    def get_list(h, app, path, query, body):
        claims = require(h, app)
        if not claims:
            return
        try:
            try:
                limit = min(max(int((query.get("limit") or ["500"])[0]), 1), 2000)
                offset = max(int((query.get("offset") or ["0"])[0]), 0)
            except ValueError:
                raise FindingError("limit and offset are whole numbers") from None
            one = {k: (query.get(k) or [None])[0] for k in ("rule", "outcome", "from", "to")}
            try:  # #534: the findings a rule's count is of
                raised = (float(one["from"]), float(one["to"])) if one["from"] and one["to"] else None
                if raised and not all(math.isfinite(x) for x in raised):
                    raise ValueError
            except ValueError:
                raise FindingError("from and to are times in seconds") from None
            ids = None
            if query.get("ids"):  # #420: Today's "Not shown" link: whole numbers, at most IDS_MAX
                ids = [x.strip() for x in query["ids"][0].split(",") if x.strip()]
                if not all(x.isdigit() and len(x) < 16 for x in ids) or len(ids) > IDS_MAX:
                    raise FindingError(f"ids is at most {IDS_MAX} finding ids, whole numbers, separated by commas")
                ids = [int(x) for x in ids]
            send_json(h, 200, listing(app, access.scope(app, claims), (query.get("site") or [None])[0],
                                      (query.get("state") or ["open"])[0], limit=limit, offset=offset,
                                      kind=(query.get("kind") or [None])[0], rule_id=one["rule"],
                                      outcome=one["outcome"], raised=raised, ids=ids,
                                      reason=((query.get("reason") or [""])[0] or "")[:200] or None))
        except FindingError as exc:
            send_json(h, exc.status, {"error": str(exc), **({"code": exc.code} if exc.code else {})})

    @app.route("GET", "/findings/by-rule")
    def get_by_rule(h, app, path, query, body):
        """#534: per rule and site, the findings raised over the past `days` (default 90) and how they ended."""
        claims = require(h, app)
        if not claims:
            return
        try:
            days = float((query.get("days") or ["90"])[0])
            if not math.isfinite(days):
                raise ValueError
            days = min(max(days, 1), 3660)
        except ValueError:
            send_json(h, 400, {"error": "days is a number"})
            return
        until = time.time()
        since = until - days * 86400
        from baler.single import clinical

        sc = access.scope(app, claims)
        send_json(h, 200, {"from": since, "to": until, "days": days, "outcomes": OUTCOMES,
                           "rules": by_rule(app, sc, since, until),
                           "withheld": clinical.withheld_by_rule(app, sc)})  # #408: on how many clinical units

    @app.route("GET", "/findings/by-unit")
    def get_by_unit(h, app, path, query, body):
        """#533: one unit's past faults and repairs (unit_past)."""
        claims = require(h, app)
        if not claims:
            return
        equip = ((query.get("equip") or [""])[0] or "").strip()[:500]
        if not equip:
            send_json(h, 400, {"error": "equip is the unit's id"})
            return
        try:
            send_json(h, 200, unit_past(app, access.scope(app, claims), equip))
        except FindingError as exc:
            send_json(h, exc.status, {"error": str(exc)})

    @app.route("POST", "/findings")
    def post_new(h, app, path, query, body):
        claims = require(h, app, "operator")
        if not claims:
            return
        try:
            f, created = raise_finding(app, json_body(h), actor_of(app, claims), access.scope(app, claims))
        except FindingError as exc:
            send_json(h, exc.status, {"error": str(exc), **({"code": exc.code} if exc.code else {})})
            return
        now = time.time()
        send_json(h, 201 if created else 200, {**with_costs(app, [public(app, f, claims, now)], now)[0],
                                               "created": created})

    @app.route("GET", "/findings/", "/findings/{n}")
    def get_one(h, app, path, query, body):
        claims = require(h, app)
        if not claims:
            return
        f = found(h, claims, int(path.strip("/").split("/")[1]))
        if f:
            now = time.time()  # #478: its cost now, the whole fault's, with its period (the frozen one kept apart)
            send_json(h, 200, with_costs(app, [public(app, f, claims, now, full=True)], now)[0])

    @app.route("PATCH", "/findings/", "/findings/{n}")
    def patch_one(h, app, path, query, body):
        claims = require(h, app, "operator")
        if not claims:
            return
        f = found(h, claims, int(path.strip("/").split("/")[1]))
        if not f:
            return
        try:
            now = time.time()
            send_json(h, 200, with_costs(app, [public(app, edit(app, f["id"], json_body(h), actor_of(app, claims)),
                                                      claims, now)], now)[0])
        except FindingError as exc:
            send_json(h, exc.status, {"error": str(exc), **({"code": exc.code} if exc.code else {})})

    @app.route("POST", "/findings/bulk")
    def post_bulk(h, app, path, query, body):
        """#572: one step on many findings, each as its own route takes it; answered per finding."""
        claims = require(h, app, "operator")
        if not claims:
            return
        req = json_body(h)
        try:
            out = bulk(app, req.get("ids"), str(req.get("action") or ""),
                       {k: v for k, v in req.items() if k not in ("ids", "action")}, actor_of(app, claims),
                       access.scope(app, claims))
        except FindingError as exc:
            send_json(h, exc.status, {"error": str(exc)})
            return
        send_json(h, 200, out)

    @app.route("POST", "/findings/",
               "/findings/{n}/(ack|assign|fixed|verify|wontfix|reopen|snooze|unsnooze|recompute)")
    def post_act(h, app, path, query, body):
        claims = require(h, app, "operator")
        if not claims:
            return
        parts = path.strip("/").split("/")
        f = found(h, claims, int(parts[1]))
        if not f:
            return
        try:
            now = time.time()
            send_json(h, 200, with_costs(app, [public(app, act(app, f["id"], parts[2], json_body(h),
                                                                actor_of(app, claims),
                                                                sc=access.scope(app, claims)), claims, now)], now)[0])
        except FindingError as exc:
            send_json(h, exc.status, {"error": str(exc), **({"code": exc.code} if exc.code else {})})
