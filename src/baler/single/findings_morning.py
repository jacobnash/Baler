"""
The morning view (research file 15 §5): one screen per site, the operator's landing page, readable on a phone
with no chart. In order:

    0 header        site, time, "since" (the last shift: the previous operator or admin to open this site's
                    morning view, or 24 hours, whichever is shorter), and how many units are reporting and judged
    0b stopped      a data feed that stopped at the site, one line each, with how many findings and units wait on
                    it and each listed under it (#397, causes.today); those findings leave the ranked places of Top
                    findings (top_of.waiting counts them; they are in left_out_ids) and are still counted in its "of"
    1 note          what the last shift left (§4.2); dismissed, it stays in the site's history
    2 action now    safety findings, critical faults, and equipment stopped that should be running, happening now
    3 zones         zones more than findings.comfort_off_by_f (2 °F) from setpoint for comfort_minutes (30) while
                    occupied, with the unit serving each (thresholds are ours, not from a standard)
    4 overrides     levels Baler holds and manual levels the controllers report, new ones first
    5 top findings  safety (never capped), then at most five of the rest, in the order RANKED says: happening
                    now, raised by hand and still open (at most two places while others wait, #420), not judged,
                    not happening now; within each: comfort likely, cost per day (costed before not costed),
                    oldest first. Each row says why it ranks where it does, and what to do next (next_step, #390);
                    top_of.left_out counts what the cap left out, by group, and the page says it, with a link to
                    exactly those findings (top_of.link)
    6 came back     recurred, fixed and waiting for data, ready to confirm, overdue
    7 not checked   units not reporting or not judged, with the reason in words (#389: "Not checked", never
                    healthy, never a fault); the data items are the System line's
    8 totals        fault, fault earlier (not now), open finding (raised by hand), healthy, partly checked (no
                    fault on the checks that could run, #466), not judged, not reporting, out of service: they add
                    up to the unit count; a unit in fault links its leading finding and says its next step

Every unit carries exactly one state in words (§5.3), from THE one definition (unit_health.units, #403): healthy
only if every rule that applies to it ran inside its window and found nothing. "Not judged" and "not reporting"
are never counted as healthy. A unit no enabled rule checks is "not judged: no rule checks it"; one no rule for
its kind can run on is "not judged: none of its N checks can run" (#466).

NOT_JUDGED holds further sources of "not judged" (unit, reason): the trend audit adds its own. Empty is fine.

    GET  /morning?site=                    any role (a viewer sees no actions, and is told who can act)
    GET  /morning/notes?site=              the site's notes, dismissed ones too (any role)
    POST /morning/notes {site, text}       operator
    POST /morning/notes/<n>/dismiss        operator
"""

from __future__ import annotations

import json
import logging
import re
import time
from urllib.parse import quote

from baler import hisquery as _hq  # record ids into filters: _hq.ref
from baler.single import findings as fx

log = logging.getLogger(__name__)

CAP = 5
# the order rank() sorts by, in the words the page prints under the list (top_of.rule): change them together
RANKED = (
    "safety findings first, all of them (those here cannot be judged now or are not on now, in that order, oldest "
    "first; the others are under Action now); then up to five more: faults on now, then findings raised by hand "
    "and still open (at most two of the five while other findings wait), then findings that cannot be judged now, "
    "then faults not on now; within each: comfort first, then the highest cost a day (one with a cost before one "
    "without), then the oldest")
BY_HAND_PLACES = 2  # #420: RANKED's "at most two": old complaints never take every place from the rule findings
# attention()'s answers, in the order they rank: a fault happening now is above every finding raised by hand
GROUP = {"now": 0, "by_hand": 1, "not_judged": 2, "not_now": 3}
STOPPED_RULES = ("ahu_fan_mismatch", "chiller_mismatch")
NOT_JUDGED: list = []  # callables (app, site uri, now) -> [{"equip": uri, "reason": "...", "code": a unit_health.REASONS code}]


def _ago(secs: float) -> str:
    if secs < 3600:
        return f"{max(1, int(secs // 60))} min"
    if secs < 2 * 86400:
        return f"{secs / 3600:.0f} h"
    return f"{secs / 86400:.0f} d"


def _units_of(app, pm: dict, targets) -> list[tuple]:
    """(equip URI, site URI) of each target of a calc: a point with history through the point map, any other point
    by its own equipRef and siteRef, an equipment target as itself (its siteRef). Targets it can't place: none."""
    import openhay as oh

    from baler import haystack_api as ha

    out, rest = [], []
    for t in targets:
        (out.append(pm[t]) if t in pm else rest.append(t))
    if rest:
        try:
            recs = app.backend.read_ids([oh.Ref(ha.uri_to_ref(t)) for t in rest])
        except Exception:  # noqa: BLE001 - unplaced: the caller falls back to every unit of the site
            recs = []
        for t, r in zip(rest, recs):
            if not r:
                continue
            site = getattr(r.get("siteRef"), "id", None)
            site = ha.ref_to_uri(site) if site else None
            if "equip" in r:
                out.append((t, site))
            elif getattr(r.get("equipRef"), "id", None):
                out.append((ha.ref_to_uri(r["equipRef"].id), site))
    return out


def _site_units(app, site: str) -> list[str]:
    from baler import haystack_api as ha

    try:
        return [ha.ref_to_uri(r["id"].id) for r in app.backend.read_filter(
            f"equip and siteRef=={_hq.ref(ha.uri_to_ref(site))}", None)]
    except Exception:  # noqa: BLE001
        return []


def _calc_not_judged(app, site: str, now: float) -> list[dict]:
    """Points a fault calc could not judge in the last day (calc_failed): "not judged: the rule raised". A record of
    the whole run ("*": every target) is each of the calc's targets as unit_health reads them (the one definition,
    #403): points by the point map or their own equipRef, equipment as itself; when those can't be told, or place
    no unit at all, every unit of the site (review LOW-1)."""
    from baler.single import unit_health

    pm = fx._point_map(app)
    with app.pool.connection() as conn:
        rows = conn.execute("SELECT f.target, c.name, f.kind, f.error, c.id FROM calc_failed f JOIN calcs c ON "
                            "c.id = f.calc_id AND c.version = f.version WHERE f.stage = 0 AND f.to_ts > ? AND "
                            "c.shape = 'periods'", (now - 86400,)).fetchall()
    every = None
    if any(t == "*" for t, *_x in rows):
        every = {r.calc_id: r.targets for r in unit_health.rules(app, now) if r.calc_id is not None}
    out, seen = [], set()
    for target, name, kind, err, cid in rows:
        why = "no data to judge" if kind == "absent" else "the rule could not run"
        if target == "*":
            got = every.get(cid)
            hits = _units_of(app, pm, got) if got is not None else []
            if not hits:  # maps to no unit at all (targets unknown, none, or none placed): every unit of the site
                hits = [(e, site) for e in _site_units(app, site)] or [(None, site)]
        else:
            hits = [pm.get(target, (None, None))]
        for e, s in hits:
            if s == site and (target != "*" or (e, name, why) not in seen):  # a unit once for a whole-run record
                seen.add((e, name, why))
                out.append({"equip": e or target, "reason": f"{name}: {why}", "code": "time_not_judged"})
    return out


def not_judged(app, site: str, now: float) -> list[dict]:
    out = _calc_not_judged(app, site, now)
    for src in NOT_JUDGED:
        try:
            out += list(src(app, site, now) or [])
        except Exception as exc:  # noqa: BLE001 - one source failing is said, never read as "judged"
            out.append({"equip": None, "reason": f"a not-judged source failed: {exc}", "code": "other_source"})
    return out


def _cutoff(app, site: str, me: str, now: float) -> dict:
    """§5.4: the previous operator or admin on this site who isn't me, or 24 hours, whichever is shorter."""
    with app.pool.connection() as conn:
        row = conn.execute("SELECT who, at FROM morning_visits WHERE site = ? AND who != ? AND role IN ('operator', "
                           "'admin') ORDER BY at DESC LIMIT 1", (site, me)).fetchone()
    if row and row[1] > now - 86400:
        return {"at": row[1], "who": row[0], "why": "the last shift"}
    return {"at": now - 86400, "who": None, "why": "24 hours"}


def _equip_states(app, site: str, findings: list[dict], rep: dict, now: float, tz: str) -> list[dict]:
    """§5.3: one state in words for every unit of the site, from THE one definition (unit_health.units)."""
    from baler.single import unit_health

    return unit_health.units(app, site, findings, rep, now, tz)


def not_judged_rows(app, site: str, sc, now: float) -> list[dict]:
    """For the export's not-judged sheet: every unit not judged or not reporting, every unit judged on only some of
    its checks (#466: the checks that could not run, named), then every rule that could not judge, each with its
    reason; never blank."""
    tz = fx.site_tz(app, site)
    rep = fx.reporting(app, now)
    every = fx.listing(app, sc, site, "all", now, costed=False)  # a unit's state: no cost read
    out = []
    for u in _equip_states(app, site, every, rep, now, tz):
        if u["state"] in ("not_judged", "not_reporting") or u["not_checked"] or u["reasons"]:
            out.append({"what": u["dis"], "reason": u["words"],
                        "codes": list(dict.fromkeys(x["code"] for x in u["reasons"] + u["not_checked"])),
                        "since": fx.local(u["last"], tz) or "no readings stored", "state": u["state"],
                        "fully_checked": u["fully_checked"]})
    for x in not_judged(app, site, now):
        out.append({"what": x.get("equip") or "the site", "reason": x["reason"],
                    "codes": [x.get("code") or "other_source"], "since": "in the last 24 hours"})
    return out


_ZONES: dict = {}
ZONES_FOR = 60.0  # seconds a site's zone list is reused: the landing page reads it on every visit


def _zones(app, site: str, now: float, tz: str) -> list[dict]:
    """Zones off setpoint now, for long enough, while occupied (or with no occupancy sensor: said so); worked out
    at most once a minute per site."""
    key = (id(app), site)
    got = _ZONES.get(key)
    if got and 0 <= now - got[0] < ZONES_FOR and got[2] == fx.settings(app):
        return got[1]
    out = _zones_now(app, site, now, tz)
    _ZONES[key] = (now, out, fx.settings(app))
    return out


def _zones_now(app, site: str, now: float, tz: str) -> list[dict]:
    import numpy as np

    from baler import haystack_api as ha
    from baler.single import history

    s = fx.settings(app)
    off, mins = s["comfort_off_by_f"], s["comfort_minutes"]
    try:
        temps = app.backend.read_filter(f"zone and air and temp and sensor and his and siteRef=={_hq.ref(ha.uri_to_ref(site))}",
                                        2000)
    except Exception:  # noqa: BLE001
        return []
    out = []
    with app.pool.connection() as conn:
        for t in temps:
            equip = getattr(t.get("equipRef"), "id", None)
            if not equip:
                continue
            def sib(flt, equip=equip):
                return app.backend.read_filter(f"point and his and equipRef=={_hq.ref(equip)} and {flt}", 1)

            sps = sib("zone and air and temp and sp and not effective") or sib("zone and air and temp and sp")
            if not sps:
                continue
            a, b = int((now - mins * 60 - 900) * 1000), int(now * 1000) + 1
            tt, tv = history.read_arrays(conn, ha.ref_to_uri(t["id"].id), a, b)
            st, sv = history.read_arrays(conn, ha.ref_to_uri(sps[0]["id"].id), a - 6 * 3600 * 1000, b)
            if not isinstance(tv, np.ndarray) or not len(tt) or not isinstance(sv, np.ndarray) or not len(st):
                continue
            if tt[-1] < (now - 3600) * 1000:
                continue  # stale: the not-reporting block says so
            spv = np.interp(tt, st, sv)
            diff = tv - spv
            bad = np.abs(diff) > off
            if not bad[-1]:
                continue
            k = len(bad) - 1
            while k > 0 and bad[k - 1]:
                k -= 1
            since = tt[k] / 1000
            if now - since < mins * 60:
                continue
            occ = sib("occupied and sensor")
            occ_word = "occupancy not trended: taken as occupied"
            if occ:
                ot, ov = history.read_arrays(conn, ha.ref_to_uri(occ[0]["id"].id), a - 86400000, b)
                if len(ot):
                    if not bool(np.asarray(ov, dtype=float)[-1] == 1):
                        continue
                    occ_word = "occupied"
            erec = fx._records(app, [ha.ref_to_uri(equip)]).get(ha.ref_to_uri(equip)) or {}
            ahu = fx._ref_uri(erec.get("ahuRef"))
            ahu_dis = fx._dis(fx._records(app, [ahu]).get(ahu)) if ahu else None
            unit = str(t.get("unit") or "")
            out.append({"zone": str(erec.get("dis") or t.get("dis") or equip), "equip": ha.ref_to_uri(equip),
                        "ahu": ahu, "ahu_dis": ahu_dis, "temp": round(float(tv[-1]), 1),
                        "setpoint": round(float(spv[-1]), 1), "unit": unit, "off_by": round(float(diff[-1]), 1),
                        "since": since, "since_local": fx.local(since, tz), "occupancy": occ_word,
                        "rule": f"more than {off} {unit or '°F'} from setpoint for {mins} minutes while occupied "
                                "(our thresholds, site setting findings)"})
    return sorted(out, key=lambda z: -abs(z["off_by"]))


def _overrides(app, site: str, rep: dict, cutoff: float, now: float, tz: str) -> list[dict]:
    """Levels Baler holds on the site's points, and manual levels (1-8) a controller reports."""
    from baler import haystack_api as ha

    mine = {u for u, (_e, s) in rep["map"].items() if s == site}
    with app.pool.connection() as conn:
        held = conn.execute("SELECT point_uri, level, value, who, written_at, expires_at FROM point_write_levels").fetchall()
        prio = conn.execute("SELECT point_uri, active, levels, ts FROM point_priority WHERE active BETWEEN 1 AND 8").fetchall()
    rows = [(u, lv, json.loads(v), who, at, exp, "set through Baler") for u, lv, v, who, at, exp in held if u in mine]
    rows += [(u, act, (json.loads(levels) or {}).get(str(act)), None, ts, None, "reported by the controller")
             for u, act, levels, ts in prio if u in mine and not any(r[0] == u for r in rows)]
    recs = fx._records(app, [r[0] for r in rows])
    out = []
    for u, lv, v, who, at, exp, src in rows:
        rec = recs.get(u) or {}
        eq = fx._ref_uri(rec.get("equipRef"))
        out.append({"point": u, "ref": ha.uri_to_ref(u), "dis": fx._dis(rec, u), "equip": eq,
                    "equip_dis": fx._dis(fx._records(app, [eq]).get(eq)) if eq else None, "level": lv, "value": v,
                    "unit": str(rec.get("unit") or ""), "who": who or "not given by the source", "since": at,
                    "since_local": fx.local(at, tz), "for": _ago(now - at), "until_local": fx.local(exp, tz),
                    "source": src, "new": at > cutoff})
    return sorted(out, key=lambda o: (not o["new"], -o["since"]))


def attention(f: dict) -> str:
    """Exactly one of GROUP for a finding, from judgeable()'s two verdicts: the ONE answer the order (rank) and the
    left-out counts (top_of.left_out) both take, so they cannot disagree. "now": the positive verdict (a fault on
    a live point, even with another point stopped). "by_hand": no rule judges it, so it is never "happening now"
    or "not now": a person said it is a problem, and it stays until a person acts on it. "not_judged": its rule
    cannot judge it now (data stopped, not checked): not known, which is not "not_now". Total: a finding with no
    kind or no verdict is "not_judged", never an error."""
    if f.get("kind") == "manual":
        return "by_hand"
    j = f.get("judgeable") or {}
    if not f.get("kind"):
        return "not_judged"
    return "now" if j.get("on") else "not_now" if j.get("ok") else "not_judged"


def rank(f: dict, comfort_equips: set[str]) -> tuple[tuple, str]:
    """§5.2: the sort key and the chip saying why."""
    cost = f.get("cost") or {}
    if f["class"] == "safety":
        tier, chip = 0, "SAFETY"
    elif f["class"] == "comfort" or f["subject"] in comfort_equips:
        tier, chip = 1, "COMFORT"
    elif cost.get("costed") and cost.get("per_day") is not None:  # #476 review H4: the past week's cost a day
        tier, chip = 2, (f"{cost['per_day']:,.0f} {cost.get('currency') or ''}".rstrip() + "/day, past week"
                         f"{' est' if cost.get('estimated') else ''}")
    elif cost.get("costed"):  # no priced hours in the past week: its total with its period, ranked as not costed
        p = cost.get("period") or {}
        tier, chip = 3, (f"{cost['cost']:,.2f} {cost.get('currency') or ''}".rstrip()
                         + f", {(p.get('start_local') or '')[:10]} to {(p.get('end_local') or p.get('at_local') or '')[:10]}")
    elif cost.get("range"):  # #476: hours with no occupancy data: a range, never one figure, so not ranked by it
        tier, chip = 3, "cost range"
    else:
        tier, chip = 3, "no tariff" if cost.get("tariff") == "no tariff" else "not costed"
    # RANKED (#387): safety before all, whatever its group; then the group, whatever the class; then the class
    # tiers as before, and the finding's number so that the order is the same on every read
    return (min(tier, 1), GROUP[attention(f)], tier, -(cost.get("per_day") or 0) if tier == 2 else 0, f["first_seen"],
            f["number"]), chip


def _places(rest: list) -> list:
    """#420: the CAP places of the ranked list (safety apart), in its order: findings raised by hand take at most
    BY_HAND_PLACES of them while other findings wait, and every place nothing else wants."""
    hand = [f["id"] for _kc, f in rest if attention(f) == "by_hand"]
    keep = set(hand[:max(BY_HAND_PLACES, CAP - (len(rest) - len(hand)))])
    return [x for x in rest if attention(x[1]) != "by_hand" or x[1]["id"] in keep][:CAP]


def next_step(f: dict, can_act: bool = True) -> str | None:
    """#390: what to do next with a finding, in a few words, from what it already holds, never beside its row
    saying otherwise. A repair reported: its check, as the check stands (its data stopped: the finding's own
    not-judged words; conditions not seen: which); an owner: who and by when; new with nobody on it: acknowledge it;
    else its "Check first" advice (the first sentence); else that nobody has it yet. A reader who cannot act
    (can_act False) is given only what the finding's state says, never an instruction. None for one closed."""
    cs = f.get("check_state") or {}
    st = cs.get("status")
    if f["state"] in fx.CLOSED:
        return None
    if f["state"] == "fixed":
        if st == "not_judged":
            return f"{(f.get('judgeable') or {}).get('words') or cs.get('reason')}: the repair check cannot run"
        if st == "still_on":
            return ("look again: " if can_act else "") + "the fault is still on after the repair"
        if st == "ready":
            return "confirm the repair" if can_act else "the repair is ready to be confirmed"
        if st == "manual":
            return "confirm the repair" if can_act else "the repair waits for a person to confirm it"
        if cs.get("reason"):  # conditions not seen since the fix, a clock restarted: in the check's own words
            return f"waiting on the repair check: {cs['reason']}"
        return f"waiting on the repair check ({cs.get('days_clear', 0)} of {cs.get('of', '?')} days clear)"
    if f.get("owner_name"):
        return f"assigned to {f['owner_name']}" + (f", due {f['due_local']}" if f.get("due_local") else "")
    if not can_act:
        return None
    if f["state"] == "new":
        return "acknowledge"
    advice = (f.get("action") or "").strip()
    if advice:
        return "check first: " + re.split(r"(?<=[.!?])\s", advice, maxsplit=1)[0]
    return "assign it to someone"


def _item(f: dict, chip: str | None, now: float, cutoff: float, can_act: bool = True) -> dict:
    return {"id": f["id"], "ref": f["ref"], "title": f["title"], "equip_dis": f["equip_dis"], "location": f["location"],
            "class": f["class"], "state": f["state"], "state_word": f["state_word"], "occurring": f["occurring"],
            # #475: since when, or only when it was found, as every page says it (fault_dates, through public())
            "chip": chip, "age": _ago(now - f["start"]) if f["start_known"] else f"found {_ago(now - f['start'])} ago",
            "since_local": f["start_words"], "start": f["start"], "start_known": f["start_known"],
            "events": f["timeline"]["count"], "hours": f["timeline"]["hours"], "owner": f["owner_name"], "due_local": f["due_local"], "overdue": f["overdue"],
            # found in history (#396): recorded in the period, but never a new fault
            "new": (f["first_seen"] > cutoff or f["created_at"] > cutoff) and not f.get("from_history"),
            "check": f.get("check_state"),
            "judgeable": f["judgeable"], "can_verify": f["can_verify"],
            "cost": f.get("cost"), "action": f["action"], "from_history": f.get("from_history"),
            "next": next_step(f, can_act)}


def _unit_next(units: list[dict], every: list[dict], can_act: bool = True) -> None:
    """#390: each unit in fault names the finding on now that leads its faults (safety first, then the oldest) and
    its next step (next_step); only from the findings the reader's list holds."""
    for u in units:
        if u["state"] != "fault":
            continue
        on = sorted((f for f in every if f["subject"] == u["equip"] and f["kind"] != "data"
                     and f["state"] not in fx.CLOSED and (f.get("judgeable") or {}).get("on")),
                    key=lambda f: (f["class"] != "safety", f["first_seen"], f["number"]))
        if on:
            u["finding"] = {"id": on[0]["id"], "ref": on[0]["ref"]}
            u["next"] = next_step(on[0], can_act)


NOTICE_WORDS = {"stopped_by_hand": "stopped by hand", "driver_missing": "cannot run: its driver is not installed",
                "driver_not_running": "cannot run: its driver is not running"}


def _connection_notices(app, site: str, tz: str) -> list[dict]:
    """#489: what connectors.notices says about the connections that feed this site, each in words with its time on
    the site's clock. A failure to read them is said, never taken as "nothing to look at"."""
    from baler.single import connectors

    try:
        got = connectors.notices(app, [site])
    except Exception as exc:  # said on the line
        log.exception("morning: connector notices")
        return [{"state": "unknown", "name": "Connectors", "since": None, "since_local": None,
                 "words": f"Connectors: their state could not be read ({type(exc).__name__})"}]
    out = []
    for n in got:
        since = fx.local(n.get("since"), tz)
        # one connection is named by its equipment: "AHU-1 connection", never "AHU-1 stopped by hand"
        what = n["name"] if n.get("connector") == "bacnet" else f"{n['name']} connection"
        out.append({**n, "since_local": since, "words": f"{what} {NOTICE_WORDS.get(n['state'], n['state'])}"
                                                        + (f" since {since}" if since else "")})
    return out


def morning(app, claims: dict, site: str | None = None, now: float | None = None, record: bool = True) -> dict:
    from baler.single import access, causes, clinical, unit_health

    now = now or time.time()
    sc = access.scope(app, claims)
    if site == "all":
        return shift_all(app, claims, now)
    sites = access.all_sites(app)
    if access.limited(sc):
        sites = [s for s in sites if s["uri"] in sc.sites]
    if site:
        uri = access.to_uri(site)
        if not any(s["uri"] == uri for s in sites):
            raise access.NotFound(f"no such site: {site}")
    elif sites:
        uri = sites[0]["uri"]
    else:
        return {"site": None, "sites": [], "empty": "no sites yet"}
    site_dis = next(s["dis"] for s in sites if s["uri"] == uri)
    tz = fx.site_tz(app, uri)
    me = fx.actor_of(app, claims)
    cut = _cutoff(app, uri, me["email"] or me["who"], now)  # the visit key: the account, else its name
    cutoff = cut["at"]
    rep = fx.reporting(app, now)
    every = fx.listing(app, sc, uri, "all", now, closed_since=cutoff)  # never every finding ever closed
    rules = fx.all_rules(app)
    units = _equip_states(app, uri, every, rep, now, tz)
    can_act = claims.get("role") in ("operator", "admin")
    _unit_next(units, every, can_act)
    zones = _zones(app, uri, now, tz)
    comfort_equips = {z["equip"] for z in zones} | {z["ahu"] for z in zones if z["ahu"]}
    live = [f for f in every if f["kind"] != "data"]

    def stopped(f):
        return (rules.get(f["rule_id"] or "") or {}).get("pack_rule") in STOPPED_RULES

    action_now, top_pool = [], []
    for f in live:
        if f["state"] in fx.CLOSED or f["state"] == "fixed" or f["snoozed"]:
            continue
        sev = (rules.get(f["rule_id"] or "") or {}).get("severity")
        # a safety finding raised by hand has no rule to say it stopped: it stays here while open
        now_on = f["judgeable"].get("on") or (f["kind"] == "manual" and f["class"] == "safety")
        if now_on and (f["class"] == "safety" or stopped(f) or sev == "critical"):
            word = "Stopped, should be running" if stopped(f) else f["state_word"]
            action_now.append({**_item(f, "SAFETY" if f["class"] == "safety" else "ALARM", now, cutoff, can_act),
                               "state_word": word})
            continue
        top_pool.append(f)
    ranked = sorted(((rank(f, comfort_equips), f) for f in top_pool), key=lambda x: x[0][0])
    # #397: a feed that stopped is one line, with what waits on it under it: those findings leave the ranked
    # places (counted in top_of.waiting, and in left_out_ids and its link); a safety finding keeps its place too
    lines = causes.today(app, uri, every, top_pool, units, rep, tz)
    waits = {fid for c in lines for fid in c["finding_ids"]}
    safety = [x for x in ranked if x[1]["class"] == "safety"]
    rest = [x for x in ranked if x[1]["class"] != "safety" and x[1]["id"] not in waits]
    waited = [x for x in ranked if x[1]["class"] != "safety" and x[1]["id"] in waits]
    shown = _places(rest)
    held = [x for x in rest if x[1]["id"] not in {f["id"] for _kc, f in shown}]
    top = [_item(f, chip, now, cutoff, can_act) for (_k, chip), f in safety + shown]
    by_unit = {u["equip"]: u for u in units}
    for c in lines:
        c["findings"] = [_item(f, chip, now, cutoff, can_act) for (_k, chip), f in ranked if f["id"] in c["finding_ids"]]
        c["units"] = [{"equip": e, "dis": by_unit[e]["dis"], "words": by_unit[e]["words"]} for e in c.pop("unit_ids")]
        del c["finding_ids"]
        for e in (u["equip"] for u in c["units"]):
            by_unit[e]["waiting_on"] = c["key"]
    left_out = dict.fromkeys(GROUP, 0)  # what the cap holds back, by attention(): never silently missing
    not_now_out: dict[str, int] = {}  # #472: the "not now" ones held back, by which of the four they are
    for _kc, f in held:
        # #472 review M1: counted as each item says itself: one fault_dates.not_now places (a rule switched off,
        # a check that can't run now) by its state, never as "not judged" beside an item that says "Rule switched off"
        group = "not_now" if f.get("not_now") else attention(f)
        left_out[group] += 1
        if group == "not_now":
            st = (f.get("not_now") or {}).get("state") or "stopped"
            not_now_out[st] = not_now_out.get(st, 0) + 1
    came_back = []
    for f in live:
        cs = f.get("check_state") or {}
        j = f["judgeable"]
        if f["state"] == "recurred":
            kind, words = "recurred", f"Recurred: fired again after the fix ({f['last_seen_local']})"
        elif f["state"] == "fixed" and j.get("persists"):  # PERSISTS: the fault never cleared since the fix
            kind, words = "still_on", j["persists"]
        elif f["state"] == "fixed" and j["ok"] and cs.get("status") == "ready":
            kind, words = "ready", f"Ready to confirm: clear {cs.get('days_clear')} days"
        elif f["state"] == "fixed":
            kind = "waiting"
            words = ("Fixed, " + (f"{j['words']}: {j['clock']}" if not j["ok"] else
                                  cs.get("reason") or
                                  f"waiting for data ({cs.get('days_clear', 0)} of {cs.get('of', '?')} days)"))
        elif f["overdue"]:
            kind, words = "overdue", f"Overdue: due {f['due_local']}, with {f['owner_name']}"
        else:
            continue
        came_back.append({**_item(f, None, now, cutoff, can_act), "kind": kind, "words": words})
    order = {"recurred": 0, "still_on": 1, "ready": 2, "overdue": 3, "waiting": 4}
    came_back.sort(key=lambda x: order[x["kind"]])
    data_items = [_item(f, "DATA", now, cutoff, can_act) for f in every if f["kind"] == "data" and f["occurring"]
                  and f["state"] not in fx.CLOSED]
    cant = [u for u in units if u["state"] in ("not_reporting", "not_judged")]
    totals = {k: sum(1 for u in units if u["state"] == k) for k in unit_health.STATES}
    totals["units"] = len(units)
    totals["fully_checked"] = sum(1 for u in units if u["fully_checked"])
    # the census by reason: how many units not judged (or not reporting) each unit_health.REASONS code covers; and
    # apart, how many units with a check that could not run (partly checked, or a finding beside it) each covers
    not_judged_by, not_checked_by = {}, {}
    for u in units:
        for code in dict.fromkeys(x["code"] for x in u["reasons"] if u["state"] in ("not_judged", "not_reporting")):
            not_judged_by[code] = not_judged_by.get(code, 0) + 1
        for code in dict.fromkeys(x["code"] for x in u["not_checked"]):
            not_checked_by[code] = not_checked_by.get(code, 0) + 1
    marks = _since(app, every, units, cutoff, me["who"], tz, now)
    with app.pool.connection() as conn:
        rows = conn.execute("SELECT id, text, who, at, done, site FROM shift_notes WHERE site IN (?, ?) AND "
                            "dismissed_at IS NULL ORDER BY at DESC", (uri, EVERY)).fetchall()
        after = _after(conn, uri, [(r[0], r[2], r[3]) for r in rows if r[5] != EVERY], tz, now)  # #592: and after it
        notes = [{"id": i, "text": t, "who": w, "at": at, "at_local": fx.local(at, tz), "done": json.loads(d) if d else [],
                  "after": after.get(i, []), "for_all": st == EVERY} for i, t, w, at, d, st in rows]
        # a shift is a person's: an API key or another machine reading the view never moves the boundary
        if record and claims.get("role") in ("operator", "admin") and claims.get("kind") in (None, "user"):
            conn.execute("INSERT INTO morning_visits (site, who, role, at) VALUES (?,?,?,?) ON CONFLICT (site, who) "
                         "DO UPDATE SET at = excluded.at, role = excluded.role", (uri, me["email"] or me["who"], claims["role"], now))
    pool_n = len(top_pool)
    told = _connection_notices(app, uri, tz)
    said = ([fx.system_words(len(data_items))] if data_items else []) + [n["words"] for n in told]
    return {
        "site": uri, "site_dis": site_dis, "sites": sites, "tz": tz, "now": now, "now_local": fx.local(now, tz),
        "since": {**cut, "at_local": fx.local(cutoff, tz)},
        "health": health(units),
        # how far back a fault found in stored history can be (#396: findings.new_since_days)
        "history_days": fx.settings(app)["new_since_days"],
        "notes": notes, "action_now": action_now, "zones": zones,
        "overrides": _overrides(app, uri, rep, cutoff, now, tz), "top": top,
        "top_of": {"shown": len(top), "of": pool_n, "safety": len(safety), "cap": CAP, "left_out": left_out,
                   "left_out_not_now": not_now_out,
                   # #420: exactly the findings held back, and the Findings list showing only those, at this site
                   "left_out_ids": [f["id"] for _kc, f in held + waited],
                   "link": (f"#findings/?site={quote(uri, safe='')}&ids="
                            f"{','.join(str(f['id']) for _kc, f in held + waited)}" if held or waited else None),
                   "waiting": len(waited),  # #397: held back because they wait on a feed that stopped (causes)
                   "rule": RANKED},
        "came_back": came_back, "cant_vouch": cant, "causes": lines, "not_judged_by": not_judged_by,
        "not_checked_by": not_checked_by, "data_items": data_items, "totals": totals, "units": units,
        # Today is the BUILDING: the data and connection items are one System line at the top, never building
        # faults or units (they are the findings of kind data: the list's "system" filter)
        # #489: and the connections stopped by hand and connectors that cannot run, for this site only
        # (connectors.notices); the Connectors page is for an operator or admin with every site
        "system": {"count": len(data_items), "link": f"#findings/system?site={quote(uri, safe='')}",
                   "words": "; ".join(said) if said else fx.system_words(0),
                   "items": [{"id": x["id"], "ref": x["ref"], "title": x["title"]} for x in data_items],
                   "notices": told,
                   "connectors_link": "#connectors" if told and can_act and not access.limited(sc) else None},
        "marks": marks, "can_act": can_act,
        # #408: units marked as serving clinical rooms here, or a site that looks like a hospital with none marked
        "clinical": clinical.for_today(app, uri),
        "who_can_act": None if can_act else "read-only: an operator or admin can acknowledge, send, snooze or close these",
    }


HEALTH_PARTS = (("fault", "fault"), ("fault_earlier", "fault earlier (not now)"),
                ("open_finding", "open finding (raised by hand)"), ("healthy", "healthy"),
                ("partly_checked", "partly checked"), ("accepted", "closed as won't fix"), ("not_judged", "not judged"), ("not_reporting", "not reporting"),
                ("never_reported", "never reported"), ("out_of_service", "out of service"))


def health(units: list[dict]) -> dict:
    """The header: the unit count and its parts, each unit in exactly one (its state, unit_health.STATES; a unit not
    reporting that never sent a reading is "never reported"), so the parts always add up to the count. Apart from
    the parts: how many were fully checked (every check for its kind ran, #466), the only thing "judged" means in
    a total. words: the parts in words, the empty ones left out, then "N of M units fully checked"."""
    def part(u):
        if u["state"] == "not_reporting" and not u["last"]:
            return "never_reported"
        return u["state"]
    n = dict.fromkeys((k for k, _w in HEALTH_PARTS), 0)
    for u in units:
        n[part(u)] += 1  # a state with no part is a KeyError here, never a unit left out of the sum
    full = sum(1 for u in units if u["fully_checked"])
    words = ", ".join(f"{n[k]} {w}" for k, w in HEALTH_PARTS if n[k])
    words += f"{' · ' if words else ''}{full} of {len(units)} unit{'s' if len(units) != 1 else ''} fully checked"
    return {"units": len(units), **n, "fully_checked": full, "words": words}


PEOPLE = ("user", "key", "link")  # who_kind of a person's action (a key's and a repair link's too)
DONE = ("acknowledged", "assigned", "emailed", "link made", "snoozed", "won't fix", "verified", "changed")


def _said(action: str, detail) -> str:
    """#626: a hand-off ("sent") as what its email did: "emailed", else "link made"; any other action as it is."""
    if action != "sent":
        return action
    try:
        d = json.loads(detail) if isinstance(detail, str) else detail
    except ValueError:
        d = None
    return "emailed" if fx.delivery(d if isinstance(d, dict) else None)["state"] == "emailed" else "link made"
# "Since last shift"'s headings, the one that matters most first: a finding is under the first that fits (#415)
SINCE_ORDER = ("came_back", "came_back_on", "reported_fixed", "cleared", "new", "found_in_history",
               "done_by_last_shift")


def _since(app, every: list[dict], units: list[dict], cutoff: float, me: str, tz: str, now: float) -> dict:
    """§5.4: what changed since the cut-off."""
    ids = [f["id"] for f in every if f["kind"] != "data"]  # the building's: the data items are the System line's
    events = []
    if ids:
        with app.pool.connection() as conn:
            for part in (ids[i:i + 500] for i in range(0, len(ids), 500)):
                events += [(i, at, w, k, _said(a, d), n) for i, at, w, k, a, n, d in conn.execute(
                    f"SELECT finding_id, at, who, who_kind, action, note, detail FROM finding_events WHERE at > ? "
                    f"AND finding_id IN ({','.join('?' * len(part))}) ORDER BY at", (cutoff, *part))]
    by = {f["id"]: f for f in every}

    def row(fid, at, who, action, note):
        f = by[fid]
        # the state in the same words the Today list says it ("Not judged since ...", "Fault now")
        return {"id": fid, "ref": f["ref"], "title": f["title"], "at_local": fx.local(at, tz), "who": who,
                "action": action, "note": note, "state_word": f["state_word"], "from_history": f.get("from_history")}
    # One line a finding for the period (#386, #415): each under exactly one heading, the one that matters most now
    # (SINCE_ORDER), its line saying everything that happened to it in the period in order, in a few words. Found in
    # history (#396: fx.HISTORY, fx.REPLAYED) ranks as New but is never called new. Came back: after a repair (a
    # "recurred" event); Came back on: a fault the last shift had, on again in the period with no repair (a period
    # of its fault that started in it). A clear is its fault's end (fault_dates: the alarm's own clear), never the
    # last moment the sync saw it on. Done by the last shift: someone else's actions (a key's too), and nothing else
    mine: dict[int, list] = {}
    for i, at, w, k, a, n in events:
        if a in ("recurred", "reported fixed") or (k in PEOPLE and w != me and a in DONE):
            mine.setdefault(i, []).append((at, w, k, a, n))
    out: dict[str, list] = {h: [] for h in SINCE_ORDER}
    for f in every:
        if f["kind"] == "data":
            continue
        tl = f.get("timeline") or {}
        end = tl.get("end") or f["last_seen"]
        gone = (not f["occurring"] and f["judgeable"]["ok"] and end > cutoff and f["kind"] == "rule"
                and f["state"] not in fx.CLOSED)  # data that stopped is not a fault that cleared
        # a clear seen after it was recorded; one found in history that had cleared before the record was made:
        # nobody saw that clear in the period
        clr = gone and end >= f["created_at"]
        latest = tl.get("latest") or {}
        made = f["created_at"] > cutoff
        evs = mine.get(f["id"], [])
        backs = [e for e in evs if e[3] == "recurred"]
        on_again = (not made and not backs and f["kind"] == "rule" and f["state"] not in fx.CLOSED
                    and (latest.get("start") or 0) > cutoff and latest["start"] > (tl.get("start") or latest["start"]))
        said = []  # (when, words), put in order; a fault's own times where known, not when a sync recorded them
        if made:
            t0 = (f["start"] if f.get("start_known") and not f.get("from_history") and f["start"] > cutoff
                  else f["created_at"])
            said.append((t0, f"{'found in past readings' if f.get('from_history') else 'new'} {_hm(t0, tz, now)}"))
        if backs:
            n, t1 = len(backs), (latest["start"] if (latest.get("start") or 0) > cutoff else backs[-1][0])
            said.append((t1, f"came back {_hm(t1, tz, now)}" if n == 1 else
                         f"came back {'twice' if n == 2 else f'{n} times'}, last {_hm(t1, tz, now)}"))
        for at, w, k, a, _n in evs:
            if a != "recurred":
                said.append((at, f"{a} {_hm(at, tz, now)}" + (f" by {w}" if k in PEOPLE else "")))
        if on_again:
            said.append((latest["start"], f"on again {_hm(latest['start'], tz, now)}"))
        if clr:
            said.append((end, f"cleared {_hm(end, tz, now)}"))
        acts = [e for e in evs if e[3] != "recurred"]
        fixes = [e for e in acts if e[3] == "reported fixed"]
        if backs:
            head, at, who, action = "came_back", backs[-1][0], backs[-1][1], "recurred"
        elif on_again:
            head, at, who, action = "came_back_on", latest["start"], None, "came back on"
        elif fixes:
            head, at, who, action = "reported_fixed", fixes[-1][0], fixes[-1][1], "reported fixed"
        elif clr:  # the last shift's, or first recorded in the period, and cleared in it
            head, at, who, action = "cleared", end, None, "cleared"
        elif made:
            head = "found_in_history" if f.get("from_history") else "new"
            at, who, action = f["created_at"], None, "found in history" if f.get("from_history") else "new"
        elif acts:
            head, at, who, action = "done_by_last_shift", acts[-1][0], acts[-1][1], acts[-1][3]
        else:
            continue
        out[head].append({**row(f["id"], at, who, action, f.get("from_history") if head == "found_in_history" else None),
                          "words": " · ".join(w for _at, w in sorted(said, key=lambda x: x[0])),
                          "cleared_local": fx.local(end, tz) if clr else None})
    out["went_quiet"] = [{"dis": u["dis"], "last_local": fx.local(u["last"], tz), "waiting_on": u.get("waiting_on")}
                         for u in units
                         if u["state"] == "not_reporting" and u["last"] and u["last"] > cutoff]
    return out


def _hm(at: float, tz: str, now: float) -> str:
    """A time in a line of "Since last shift", on the site's clock with its zone: "14:05 EST" today, "12-27 22:40
    EST" on another day."""
    t = fx.local(at, tz)
    return t[11:] if t[:10] == fx.local(now, tz)[:10] else t[5:]


# ------------------------------------------------------------------ the shift note (§4.2)

EVERY = "*"  # shift_notes.site of a note left for every site
NOTE_HOURS = 16  # how far back a note lists its writer's actions, and how long after it it goes on listing them


def _done(conn, site: str, who: str, kind: str, a: float, b: float) -> list[tuple]:
    """(number, title, action, at) of what `who` did on this site's findings in (a, b]."""
    return [(n, t, _said(act, d), at) for n, t, act, at, d in conn.execute(
        "SELECT f.number, f.title, e.action, e.at, e.detail FROM finding_events e JOIN findings f ON f.id = e.finding_id "
        "WHERE e.at > ? AND e.at <= ? AND e.who = ? AND e.who_kind = ? AND f.site = ? AND e.action IN ('acknowledged', "
        "'assigned', 'sent', 'snoozed', 'reported fixed', 'verified', \"won't fix\") ORDER BY e.at",
        (a, b, who, kind, site))]


def add_note(app, claims: dict, site: str, text: str, now: float | None = None) -> dict:
    """A note to the next shift, with the list of what this person did on the findings since their last note."""
    now = now or time.time()
    me = fx.actor_of(app, claims)
    if site == EVERY:  # a note for every site lists no actions: they are on findings at sites a reader may not see
        with app.pool.connection() as conn:
            nid = conn.execute("INSERT INTO shift_notes (site, text, who, at, done) VALUES (?,?,?,?,?) RETURNING id",
                               (EVERY, text, me["who"], now, "[]")).fetchone()[0]
        return {"id": nid, "site": EVERY, "text": text, "who": me["who"], "at": now, "done": [], "after": []}
    with app.pool.connection() as conn:
        prev = conn.execute("SELECT max(at) FROM shift_notes WHERE site = ? AND who = ?", (site, me["who"])).fetchone()[0]
        since = max(prev or 0, now - NOTE_HOURS * 3600)
        done = [{"ref": f"F-{n}", "title": t, "action": a} for n, t, a, _at in _done(conn, site, me["who"], me["kind"],
                                                                                    since, now)]
        nid = conn.execute("INSERT INTO shift_notes (site, text, who, at, done) VALUES (?,?,?,?,?) RETURNING id",
                           (site, text, me["who"], now, json.dumps(done))).fetchone()[0]
    return {"id": nid, "site": site, "text": text, "who": me["who"], "at": now, "done": done, "after": []}


def _after(conn, site: str, rows: list[tuple], tz: str, now: float) -> dict[int, list[dict]]:
    """#592: {note id: what its writer did on this site's findings after it}, read when the notes are read, up to
    the next note left on this site (whoever left it) and at most NOTE_HOURS after it: an action taken after the
    note is still the next shift's to see. rows: (id, who, at). A note records its writer by name, not the kind of
    account: a note is a person's (an operator's or admin's, by the page), so their actions as a user."""
    ats = sorted(at for (at,) in conn.execute("SELECT at FROM shift_notes WHERE site = ?", (site,)))
    out = {}
    for nid, who, at in rows:
        until = min([x for x in ats if x > at][:1] + [at + NOTE_HOURS * 3600, now])
        out[nid] = [{"ref": f"F-{n}", "title": t, "action": a, "at_local": fx.local(t_at, tz)}
                    for n, t, a, t_at in _done(conn, site, who, "user", at, until)]
    return out


def notes(app, site: str, tz: str, now: float | None = None) -> list[dict]:
    now = now or time.time()
    with app.pool.connection() as conn:
        rows = conn.execute("SELECT id, text, who, at, done, dismissed_at, dismissed_by, site FROM shift_notes WHERE "
                            "site IN (?, ?) ORDER BY at DESC LIMIT 500", (site, EVERY)).fetchall()
        after = _after(conn, site, [(r[0], r[2], r[3]) for r in rows if r[7] != EVERY], tz, now)
    return [{"id": i, "text": t, "who": w, "at": at, "at_local": fx.local(at, tz), "done": json.loads(d) if d else [],
             "after": after.get(i, []), "dismissed_at": da, "dismissed_by": db, "for_all": st == EVERY}
            for i, t, w, at, d, da, db, st in rows]


SHIFT_DONE = ("acknowledged", "assigned", "sent", "snoozed", "reported fixed", "verified", "won't fix")


def shift_all(app, claims: dict, now: float | None = None) -> dict:
    """#564: the last shift across every site the reader may see, one site after another: the notes left for a site,
    and what people did on its findings in the last NOTE_HOURS. A note left for every site is only a note: it names
    no site. Two queries, whatever the number of sites; a site with nothing to say is left out."""
    from baler.single import access

    now = now or time.time()
    sc = access.scope(app, claims)
    sites = [s for s in access.all_sites(app) if not access.limited(sc) or s["uri"] in sc.sites]
    uris = [s["uri"] for s in sites]
    mark = ",".join("?" * len(uris))
    with app.pool.connection() as conn:
        notes = conn.execute(f"SELECT id, text, who, at, site FROM shift_notes WHERE dismissed_at IS NULL AND "
                             f"(site = ? OR site IN ({mark})) ORDER BY at DESC", (EVERY, *uris)).fetchall()
        acts = conn.execute(
            f"SELECT f.site, f.number, f.title, e.action, e.detail, e.who, e.at, f.subject FROM finding_events e JOIN findings f "
            f"ON f.id = e.finding_id WHERE e.at > ? AND e.who_kind IN ({','.join('?' * len(PEOPLE))}) AND e.action IN "
            f"({','.join('?' * len(SHIFT_DONE))}) AND f.site IN ({mark}) ORDER BY e.at DESC",
            (now - NOTE_HOURS * 3600, *PEOPLE, *SHIFT_DONE, *uris)).fetchall() if uris else []
    tzs = {u: fx.site_tz(app, u) for u in uris}
    tz0 = tzs[uris[0]] if uris else "UTC"
    by = {s["uri"]: {"uri": s["uri"], "dis": s["dis"], "notes": [], "done": []} for s in sites}
    for i, t, w, at, st in notes:
        if st != EVERY:
            by[st]["notes"].append({"id": i, "text": t, "who": w, "at": at, "at_local": fx.local(at, tzs[st])})
    for st, n, title, a, d, w, at, subject in acts:
        if not fx.visible(sc, {"site": st, "subject": subject or ""}):  # as the Findings list: a unit outside the
            continue                                                   # reader's scope hides its finding here too
        by[st]["done"].append({"ref": f"F-{n}", "title": title, "action": _said(a, d), "who": w,
                               "at_local": fx.local(at, tzs[st])})
    for_all = [{"id": i, "text": t, "who": w, "at": at, "at_local": fx.local(at, tz0)} for i, t, w, at, st in notes
               if st == EVERY]
    can_act = claims.get("role") in ("operator", "admin")
    return {"every": True, "sites": sites, "now": now, "hours": NOTE_HOURS, "notes_for_all": for_all,
            "by_site": [b for b in by.values() if b["notes"] or b["done"]], "can_act": can_act,
            "can_leave_for_all": can_act and not access.limited(sc)}


def register(app) -> None:
    from baler.single import access
    from baler.single.app import json_body, require, send_json

    def site_of(claims, raw) -> str | None:
        sc = access.scope(app, claims)
        if not isinstance(raw, str) or not raw.strip():
            return None
        uri = access.to_uri(raw)
        ok = any(s["uri"] == uri for s in access.all_sites(app)) and (not access.limited(sc) or uri in sc.sites)
        return uri if ok else None

    @app.route("GET", "/morning")
    def get_morning(h, app, path, query, body):
        claims = require(h, app)
        if not claims:
            return
        try:
            send_json(h, 200, morning(app, claims, (query.get("site") or [None])[0]))
        except access.NotFound as exc:
            send_json(h, 404, {"error": str(exc)})

    @app.route("GET", "/morning/notes")
    def get_notes(h, app, path, query, body):
        claims = require(h, app)
        if not claims:
            return
        uri = site_of(claims, (query.get("site") or [""])[0])
        if uri is None:
            send_json(h, 404, {"error": "no such site"})
            return
        send_json(h, 200, notes(app, uri, fx.site_tz(app, uri), time.time()))

    @app.route("POST", "/morning/notes")
    def post_note(h, app, path, query, body):
        claims = require(h, app, "operator")
        if not claims:
            return
        req = json_body(h)
        if req.get("site") == "all":
            if access.limited(access.scope(app, claims)):
                send_json(h, 403, {"error": "a note for every site needs access to every site"})
                return
            uri = EVERY
        else:
            uri = site_of(claims, req.get("site"))
        if uri is None:
            send_json(h, 404, {"error": "no such site"})
            return
        text = req.get("text")
        if not isinstance(text, str) or not text.strip():
            send_json(h, 400, {"error": "text is the note: what the next shift should know"})
            return
        send_json(h, 201, add_note(app, claims, uri, text.strip()[:4000]))

    @app.route("POST", "/morning/", "/morning/notes/{n}/dismiss")
    def dismiss(h, app, path, query, body):
        claims = require(h, app, "operator")
        if not claims:
            return
        nid = int(path.strip("/").split("/")[2])
        with app.pool.connection() as conn:
            row = conn.execute("SELECT site FROM shift_notes WHERE id = ?", (nid,)).fetchone()
        sc = access.scope(app, claims)
        if row is None or (access.limited(sc) and row[0] not in sc.sites):
            send_json(h, 404, {"error": "no such note"})
            return
        who = fx.actor_of(app, claims)["who"]
        with app.pool.connection() as conn:
            n = conn.execute("UPDATE shift_notes SET dismissed_at = ?, dismissed_by = ? WHERE id = ? AND dismissed_at IS "
                             "NULL", (time.time(), who, nid)).rowcount
        send_json(h, 200 if n else 409, {"ok": bool(n)} if n else {"error": "already dismissed"})
