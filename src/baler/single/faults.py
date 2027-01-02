"""
Fault history for single-node Baler: each rule's results over time, per
equipment. This is SkySpark's "sparks" view, built from the alarm list.

Every alarm a rule (or a controller) opened is an interval, from opened_at
to cleared_at, or to now while it is still open. Over a period, grouped by
rule and equip:

    hours        time the equip was in that fault (overlapping alarms on several of
                 its points count once), clipped to the period
    occurrences  fault spans that overlap the period: on one point, the parts of a split period count
                 once, and so does a backfill over live time; a clear and a new open are two
    cost         hours x the rule's cost_per_hour (blank when the rule has none)
    intervals    the clipped [start, end] spans, epoch seconds: the timeline

and the same totals per site and per rule, so a portfolio can be ranked.
Alarms from a rule replayed over stored history (alarms.backfill) count
here like any other and are flagged `backfilled` (they are never notified
and never in the alarm list).
SkySpark records a spark per rule, target and day; Baler keeps the alarm
intervals and computes any period from them, so there is no extra store
and no daily rollup job. (Difference noted: no per-day spark records.)

Not judged is not clean (rule-engine audit G6): `judgement` says, per
equipment and per site, which rules could not judge it now and why (no run
status, a status gone quiet, occupancy or a unit unknown, a trend too
coarse), apart from those that judged it and found nothing. It is never
counted as a fault, and never left out.

    GET /faults?range=pastWeek&sites=a,b&equips=..     anyone logged in
"""

from __future__ import annotations

import itertools
import json
import logging
import math
import weakref

from baler.single import ranges

log = logging.getLogger(__name__)

UNKNOWN = "(no equip)"


def _merge(spans: list[tuple[float, float]]) -> list[list[float]]:
    out: list[list[float]] = []
    for a, b in sorted(spans):
        if out and a <= out[-1][1]:
            out[-1][1] = max(out[-1][1], b)
        else:
            out.append([a, b])
    return out


_RECS: weakref.WeakKeyDictionary = weakref.WeakKeyDictionary()  # app -> (graph generation, {id: record or None})


def _records(app, ids: list[str]) -> dict[str, dict]:
    """The records of these ids that exist, kept until the graph changes (#478: the findings list prices its
    findings on every read, from the same points)."""
    import openhay as oh

    if not ids:
        return {}
    gen = getattr(app.store, "generation", None)
    got = _RECS.get(app)
    if gen is None or not got or got[0] != gen:
        got = (gen, {})
        if gen is not None:
            _RECS[app] = got
    known = got[1]
    want = [i for i in ids if i not in known]
    if want:
        for i, r in zip(want, app.backend.read_ids([oh.Ref(i) for i in want])):
            known[i] = r or None
    return {i: known[i] for i in ids if known.get(i)}


def history(app, rng: str = "pastWeek", sites: list | None = None, equips: list | None = None, scope=None,
            accepted: bool = True) -> dict:
    """`accepted` False (#469: a dashboard's default): the faults only findings closed as won't fix hold are left
    out of the rows, hours and cost; either way "accepted" says how many there were, their hours and cost, and
    whether they are in the figures."""
    from baler.single import findings as fx
    from baler.single import unit_health

    resolved = ranges.resolve_sites(app, rng, sites)
    start, end = resolved["start"], resolved["end"]
    spans = {sid: (x["start"], x["end"]) for sid, x in resolved["sites"].items()}
    with app.pool.connection() as conn:
        # a connector down is no equipment fault (connector_alarms): the alarm list has it, fault history not
        rows = conn.execute("SELECT rule_id, point_uri, opened_at, cleared_at, backfilled, id FROM alarms "
                            "WHERE opened_at < ? AND (cleared_at IS NULL OR cleared_at > ?) AND rule_id NOT LIKE "
                            "'connector:%'", (end, start)).fetchall()
    ok = fx.accepted_alarms(app)
    took = [r for r in rows if r[5] in ok]
    if not accepted:
        rows = [r for r in rows if r[5] not in ok]
    calcs = rules_and_calcs(app)
    out = summarize(app, rows, start, end, calcs, sites, equips, spans, waiting=rejudging(app), backfill_notes=True)
    out["accepted"] = _accepted(summarize(app, took, start, end, calcs, sites, equips, spans) if took else None,
                                accepted)
    if accepted and took:  # a row of accepted faults, kept in: said so on it
        from baler import haystack_api as ha

        keys = {(r[0], r[1]) for r in took}
        for r in out["rows"]:
            r["accepted"] = any((r["rule_id"], ha.ref_to_uri(p)) in keys for p in r.get("point_ids") or [])
    out["judgement"] = judgement(app, out["rows"], sites, equips, scope)
    from baler.single import rule_verdict

    out["rows"] = rule_verdict.previous_version(app, rows, out["rows"])  # #502: a rule edited since, said so
    for s in out["by_site"]:  # a site's equipment that couldn't be judged, beside its faults
        j = out["judgement"]["by_site"].get(s["site"]) or {}
        # #466: the site's units by state, as Today counts them; judged_clean is its healthy count
        # (units_<state>: never confused with the row's own "faults", the faults counted in the range)
        s.update(**{f"units_{k}": j.get(k, 0) for k in unit_health.STATES}, fully_checked=j.get("fully_checked", 0),
                 judged_clean=j.get("healthy", 0), not_applicable=j.get("units_not_applicable", 0),
                 points_not_judged=j.get("points_not_judged", 0))
    return out | {"range": rng, "resolved": resolved}


def _says(e: dict) -> str:
    from baler.single.health_safety import text

    def named(x):  # a reason of the unit's own (not reporting, a sensor rule failed) names its rule in its words
        return f" ({', '.join(x['rules'])})" if x["rules"] else ""
    bits = [f"{text(x['reason'])}{named(x)}" for x in e["not_judged"]]
    bits += [f"{x['reason']}{named(x)}" for x in e.get("not_applicable") or []]
    if e["faults"]:
        bits.insert(0, f"{e['faults']} fault{'s' if e['faults'] != 1 else ''}")
    elif e["fully_checked"] and e["state"] == "healthy":  # judged: every check for its kind ran (#466)
        bits.append("judged, no fault")
    elif e["checked"]:
        bits.append(f"checked on {e['checked']} of {e['of']} check{'s' if e['of'] != 1 else ''}, no fault")
    return "; ".join(bits)


def judgement(app, rows: list, sites: list | None = None, equips: list | None = None, scope=None,
              now: float | None = None) -> dict:
    """What the rules said about each unit, beside its faults in the range: {"equips": [{equip, equip_dis, site,
    site_dis, state, health, fully_checked, faults, judged_rules, checked, of, not_judged: [{reason, rules, detail}],
    not_applicable, says}], "by_site": {site: {<state>: n, ..., "fully_checked", "clean", "units": {state: n}}},
    "not_judged", "clean", "fully_checked", "units"}.

    Every unit of every site in scope, and its state, is unit_health's one answer (#466: units(), the census Today
    reads; never a second definition here). `state` (and `health`, the same) is its state on Today, the same word
    (unit_health.STATES); `fully_checked` whether every check for its kind ran; `checked` of `of` the checks for its
    kind that ran, and not_judged/not_applicable its checks that did not run, by why; `faults` its faults in the
    range. by_site counts are Today's for the same site. "clean" (top level and by site) is Today's healthy count,
    kept for older readers: the only "judged, no fault" number a page prints.
    points_not_judged: the points some rule's last word called not judged (alarms.judgement), by site; a rule not
    about the unit's kind that could not judge one of its points is listed with the unit too (it never changes the
    unit's state: Today's)."""
    import time as _t

    from baler import haystack_api as ha
    from baler.single import access, unit_health
    from baler.single import findings as fx

    now = _t.time() if now is None else now
    ctx = unit_health.estate(app, now)  # the whole estate's inputs, read once for every site (not per site)
    js = [j for j in ctx["judgement"] if not j["judged"] and (scope is None or scope.allows(j["point_uri"]))]
    pm = fx._point_map(app)
    point_nj: dict = {}  # equip URI: [(rule key, rule, reason, detail)]: what point rules could not judge on it
    for j in js:
        unit = (pm.get(j["point_uri"]) or (None, None))[0]
        if unit:
            point_nj.setdefault(unit, []).append((j["rule_id"], j["rule"], j["reason"], j["detail"]))
    pids = list(dict.fromkeys(ha.uri_to_ref(j["point_uri"]) for j in js))
    nj_points: dict = {}  # site: the points some rule could not judge now
    for pid, rec in _records(app, pids).items():
        site = getattr(rec.get("siteRef"), "id", None)
        nj_points.setdefault(site, set()).add(pid)
    faults: dict = {}
    for r in rows:
        k = r["equip"] or (r["point_ids"][0] if r.get("point_ids") else None)
        faults[k] = faults.get(k, 0) + 1
    out, by_site, units = [], {}, {}
    for s in access.all_sites(app):
        if (sites and s["id"] not in sites) or (scope is not None and not scope.allows(s["uri"])):
            continue
        for u in unit_health.site_units(app, s["uri"], now, ctx):
            eid = ha.uri_to_ref(u["equip"])
            if (equips and eid not in equips) or (scope is not None and not scope.allows(u["equip"])):
                continue
            nj: dict = {}
            na: dict = {}
            for x in u["checks"]:
                if x["state"] == "not_run":
                    why = x["why"] if x["code"] not in unit_health.RULE_CODES else f"{x['why'][:1].upper()}{x['why'][1:]}"
                    got = nj.setdefault(why, {"rules": set(), "detail": x.get("detail"),
                                              **({"code": x["code"]} if x["code"] in unit_health.RULE_CODES else {})})
                    got["rules"].add(x["rule"])
                elif x["state"] == "not_applicable":
                    na.setdefault(x["why"], set()).add(x["rule"])
            for _key, rule, why, detail in point_nj.get(u["equip"], ()):
                # each rule's last word on each of its points that it could not judge (its own words: one not about
                # its kind, or a check that judged its other points, too): said beside its checks, never its state
                nj.setdefault(why or "an input unknown", {"rules": set(), "detail": detail})["rules"].add(rule)
            # a unit whose only checks do not apply (a cooling-only VAV with the reheat check alone): not judged on
            # Today, listed apart here as not applicable (never clean, never a check that could not run)
            only_na = na and u["state"] == "not_judged" and all(x["code"] == "no_rule_checks" for x in u["reasons"])
            named = tuple(f"{x['rule']}: " for x in u["checks"] if x["state"] == "not_run")
            # the unit's own: not reporting, no rule checks it, a rule not about its kind (a sensor rule) that could
            # not check it now (unit_health.missed, in any state: a unit not reporting names its failed rules too)
            for x in ([] if only_na else u["reasons"]) + u["missed"]:
                if not x["words"].startswith(named or ("\0",)):
                    nj.setdefault(x["words"], {"rules": set(), "detail": None, "code": x["code"]})
            e = {"equip": eid, "equip_dis": u["dis"], "site": s["id"], "site_dis": s["dis"],
                 # #466: its state is Today's, the same word (unit_health.STATES); `health` the same, kept for readers
                 "state": u["state"], "health": u["state"], "fully_checked": u["fully_checked"],
                 "faults": faults.get(eid, 0), "judged_rules": u["checked"], "checked": u["checked"], "of": u["of"],
                 "not_judged": [{"reason": k, "rules": sorted(v["rules"]), "detail": v["detail"],
                                 **({"code": v["code"]} if v.get("code") else {})} for k, v in sorted(nj.items())],
                 "not_applicable": [{"reason": k, "rules": sorted(v)} for k, v in sorted(na.items())],
                 "health_words": u["words"]}
            short = sorted({x["rule"] for x in u["checks"] if x["code"] == "points_missing"})
            if short:
                e["insufficient"] = short
            # its health in words with the rules that could not check it (#403): the same text as "says"
            e["says"] = e["words"] = _says(e)
            out.append(e)
            units[u["state"]] = units.get(u["state"], 0) + 1
            # the site's counts are Today's for the same site: one per state, and how many were fully checked
            b = by_site.setdefault(s["id"], {"site_dis": s["dis"], **dict.fromkeys(unit_health.STATES, 0),
                                             "fully_checked": 0, "clean": 0,
                                             "points_not_judged": len(nj_points.get(s["id"], ())),
                                             "units_insufficient": 0, "units_not_applicable": 0, "units": {}})
            b[u["state"]] += 1
            b["fully_checked"] += u["fully_checked"]
            b["clean"] = b["healthy"]  # older readers' "judged, no fault": Today's healthy, nothing else
            b["units"][u["state"]] = b["units"].get(u["state"], 0) + 1
            b["units_insufficient"] += bool(short)
            b["units_not_applicable"] += bool(na)
    order = {k: i for i, k in enumerate(("not_judged", "not_reporting", "fault", "open_finding", "fault_earlier",
                                         "partly_checked", "accepted", "healthy", "out_of_service"))}
    out.sort(key=lambda e: (order[e["state"]], str(e["site_dis"]), str(e["equip_dis"])))
    return {"equips": out, "by_site": by_site, "not_judged": sum(1 for e in out if e["not_judged"]),
            "points_not_judged": sum(len(v) for k, v in nj_points.items()
                                     if not sites or k in sites),
            "units_insufficient": sum(1 for e in out if e.get("insufficient")),
            "units_not_applicable": sum(1 for e in out if e["not_applicable"]),
            "clean": units.get("healthy", 0), "fully_checked": sum(1 for e in out if e["fully_checked"]),
            "units": units}


def _rejudging_says(n: int) -> str | None:
    return f"an override changed for {n} of its points: the next pass judges {'it' if n == 1 else 'them'} again" \
        if n else None

_REJUDGING: weakref.WeakKeyDictionary = weakref.WeakKeyDictionary()  # app -> {calc: (worked out from, waiting)}


def rejudging(app) -> dict[str, set[str]]:
    """{fault rule_id: point refs} a periods calc has yet to judge again since an override on them was set or
    cleared (the next pass does; until then the faults shown are from the values it had)."""
    import json

    from baler import haystack_api as ha
    from baler.single import calc_params, calc_periods

    with app.pool.connection() as conn:
        ids = [c for (c,) in conn.execute(
            "SELECT DISTINCT calc_id FROM calc_params UNION SELECT DISTINCT calc_id FROM calc_spans "
            "WHERE params_hash LIKE 'p:%'").fetchall()]
    seen = _REJUDGING.setdefault(app, {})
    out = {}
    for cid in ids:
        # worked out again only when the definition, its overrides or what its points were judged with change
        # (a page load reads no records otherwise: values() reads every equip). values() reads the overrides
        # again, so what it worked out is kept, and served, only if nothing changed meanwhile: a request that
        # began before an override changed never stores, or returns, an answer mixing before and after
        for _try in range(3):
            mark = _rejudge_mark(app, cid)
            if mark is None:
                break
            was = seen.get(cid)
            if was and was[0] == mark:
                moved = was[1]
                break
            raw, _ovs, hashes = mark
            d = json.loads(raw)
            pv = calc_params.values(app, cid, d)
            moved = {ha.uri_to_ref(u) for u, h in hashes if not calc_params.same(h, pv.get(u))}
            if _rejudge_mark(app, cid) == mark:
                seen[cid] = (mark, moved)
                break
        else:
            moved = set()  # changing under every try: the page shows the flag on its next load
        if mark is not None and moved:
            out.setdefault(calc_periods.rule_of(cid, json.loads(mark[0]))["id"], set()).update(moved)
    return out


def _rejudge_mark(app, cid: int) -> tuple | None:
    """What rejudging() works a calc out from, read at once: its current definition, overrides and the hashes
    its points were judged with (None: not an enabled periods calc)."""
    with app.pool.connection() as conn, conn.transaction():  # one snapshot of the three
        row = conn.execute("SELECT v.definition FROM calcs c JOIN calc_versions v ON v.calc_id = c.id "
                           "AND v.version = c.version WHERE c.id = ? AND c.shape = 'periods' AND c.enabled = 1",
                           (cid,)).fetchone()
        if row is None:
            return None
        ovs = conn.execute("SELECT param, scope, scope_ref, value, at FROM calc_params WHERE calc_id = ? "
                           "ORDER BY param, scope, scope_ref", (cid,)).fetchall()
        hashes = conn.execute("SELECT target, params_hash FROM calc_spans WHERE calc_id = ? AND target != '*' "
                              "ORDER BY target", (cid,)).fetchall()
    return row[0], tuple(map(tuple, ovs)), tuple(map(tuple, hashes))

def rules_and_calcs(app, only: set | None = None) -> dict:
    """Every fault source by its alarms' rule_id: the rules, and each periods calc's current version, which
    names and costs its faults (QA B1: a calc made as a calc wrote `calc:<id>` faults that showed by that
    id with no cost). A rule moved to a calc is read from the calc: its current definition is what judged.
    only: these rule_ids' calcs are read, not every calc's (#478: a list's few faults)."""
    import json

    from baler.single import alarms, calc_periods

    out = {r["id"]: r for r in alarms.rules(app)}
    cids = None if only is None else sorted(
        {int(r[5:]) for r in only if r.startswith("calc:") and r[5:].isdigit()}
        | {int(out[r]["calc_id"]) for r in only if (out.get(r) or {}).get("calc_id")})
    with app.pool.connection() as conn:
        rows = conn.execute("SELECT c.id, v.definition FROM calcs c JOIN calc_versions v ON v.calc_id = c.id "
                            "AND v.version = c.version WHERE c.shape = 'periods' AND (? IS NULL OR c.id IN "
                            "(SELECT value FROM json_each(?)))",
                            (None if cids is None else 1, json.dumps(cids or []))).fetchall()
    for cid, definition in rows:
        r = calc_periods.rule_of(cid, json.loads(definition))
        out[r["id"]] = {**out.get(r["id"], {}), **r}
    return out


def public(f: dict) -> dict:
    """history() for the API (QA B10): every time as ISO 8601 with its offset, each fault's intervals in its
    site's zone; the epoch seconds the page's timeline does arithmetic on kept as start_ts, end_ts and
    intervals_ts."""
    res = f.get("resolved") or {}
    zone = res.get("tz") or "UTC"
    site_zone = {k: v["tz"] for k, v in (res.get("sites") or {}).items()}
    rows = []
    for r in f["rows"]:
        z = site_zone.get(r.get("site")) or zone
        rows.append({**r, "tz": z,  # #607: the zone the page shows its times in (its site's)
                     "intervals": [[ranges.iso(a, z), ranges.iso(b, z)] for a, b in r["intervals"]],
                     "intervals_ts": r["intervals"]})
    return {**f, "start": ranges.iso(f["start"], zone), "end": ranges.iso(f["end"], zone), "start_ts": f["start"],
            "end_ts": f["end"], "rows": rows, "resolved": ranges.public(f.get("resolved"))}


def evidence_kind(code) -> dict | None:
    """What evidence view a rule's faults have: an oscillation (a rule using hunting_frame) or
    short cycling (short_cycles, with its minimum run and rest), else none."""
    import re

    if not isinstance(code, str):
        return None
    if "hunting_frame(" in code:
        return {"kind": "oscillation"}
    if "short_cycles(" in code:
        def arg(k, d):
            m = re.search(rf"{k}\s*=\s*([\d.]+)", code)
            return float(m.group(1)) if m else d
        return {"kind": "cycling", "min_on": arg("min_on", 600), "min_off": arg("min_off", 300),
                "per_hour": int(arg("per_hour", 3))}
    return None


def _price(pricer, rule: dict, g: dict, intervals: list, hours: float, safety: bool) -> dict:
    """One fault group's price: {"cph", "exact" (per hour), "price" (per_hour's answer), "iv" (the spans priced),
    "off" (fault_cost.off_schedule's answer, #476), "cost" (its cost where worked out part by part), "streams"
    ({stream: (kW, rate kind)}, for _count_streams_once)}."""
    from baler.single import fault_cost

    cph = exact = rule.get("cost_per_hour")
    out = {"iv": intervals, "off": None, "cost": None, "streams": None}
    if safety:  # a health and safety finding: no cost, no savings, no "not costed"
        return {**out, "cph": None, "exact": None, "price": None}
    if cph is not None:  # a figure a person set on the rule
        return {**out, "cph": cph, "exact": exact, "price": {
            "cost_per_hour": cph, "basis": "set on the rule", "currency": pricer.tariff(g["site"]).get("currency") or None}}
    if rule.get("pack_rule") in fault_cost.OFF_SCHEDULE:  # #476: only its time outside the unit's schedule
        off = pricer.off_schedule(rule.get("pack_rule"), g["equip"], g["site"], intervals)
        price = off["price"]
        out["off"] = off
        if not price or price.get("cost_per_hour") is None:
            return {**out, "cph": None, "exact": None, "price": price}
        cur = price.get("currency") or ""
        hp = off["hours_priced"]
        out["iv"] = off["schedule"]["priced"]
        if "range" in off:  # hours with no occupancy data: a range, never one figure
            lo, hi = (_money(x) for x in off["range"])
            un = off["hours_unknown"]
            first = (f"{un:,.3f} of {hours:,.3f} h have no occupancy data; " if un > hours / 2 else "")
            return {**out, "cph": None, "exact": None, "price": {
                **price, "cost_per_hour": None,
                "not_costed": f"{first}between {lo:,.2f} and {hi:,.2f} {cur}".rstrip()
                              + f": {un:,.3f} h with no occupancy data, priced only in the higher figure "
                                f"({off['schedule']['source']})" + "".join(f"; {x}" for x in off["cool_left"])}}
        cost = sum(round(p["cost"], 2) for p in off["parts"])  # part by part, each to the cent (its formula adds up)
        eff = cost / hp if hp else 0.0
        return {**out, "cph": round(eff, 2), "exact": eff, "price": price, "cost": cost,
                "streams": {p["stream"]: (*price["coef"][p["stream"]], p["iv"]) for p in off["parts"]} or None}
    if rule.get("pack_rule") in fault_cost.COOL_SEASON:  # #618: its cooling only while the cooling command reads on
        sea = pricer.in_season(rule.get("pack_rule"), g["equip"], g["site"], intervals)
        price = sea["price"]  # its basis quotes the rate over the hours priced (in_season)
        if not price or price.get("cost_per_hour") is None:
            return {**out, "cph": None, "exact": None, "price": price}
        if not sea["read"]:  # no cooling command reading over the whole fault: no season known, so no figure
            return {**out, "cph": None, "exact": None, "price": {
                **price, "cost_per_hour": None,
                "not_costed": "its cooling is priced only while the unit's cooling command reads on, and there is "
                              "no cooling command reading over this fault"}}
        cost = sum(round(p["cost"], 2) for p in sea["parts"])  # part by part, each to the cent
        hp = sea["hours_priced"]
        eff = cost / hp if hp else 0.0  # no hour with the cooling on: 0.00 an hour, as the fan models say it
        out["iv"] = _merge([tuple(x) for p in sea["parts"] for x in p["iv"]])
        return {**out, "cph": round(eff, 2), "exact": eff, "price": price, "cost": cost, "season": sea,
                "streams": {p["stream"]: (*price["coef"][p["stream"]], p["iv"]) for p in sea["parts"]} or None}
    price = pricer.per_hour(rule.get("pack_rule"), g["equip"], g["site"], intervals)
    cph = price["cost_per_hour"] if price else None
    exact = price.get("exact_per_hour", cph) if price else None
    return {**out, "cph": cph, "exact": exact, "price": price,
            "streams": {s: (*c, None) for s, c in price["coef"].items()} if exact is not None and price.get("coef")
            else None}


def _week_part(pricer, rule: dict, g: dict, intervals: list, got: dict, w0: float) -> dict:
    """#476 review H4/M4: the part of a costed fault's cost from w0 on (its past week), in the same pass as its whole
    cost: {"w0", "cost" (unrounded, or None), "hours_priced"}. Priced as the fault's own hours from w0 would be: a fan
    fault's parts over their own spans from w0, each to the cent; a rule's figure; or the fault's own kW (its shares
    as worked out over the whole fault) at the rates in force from w0, so the week and the time before it add up to
    the whole."""
    from baler.single.fault_cost import _clip, _hours

    cut = [[w0, float("inf")]]
    off = got["off"] if got["off"] and "parts" in got["off"] else got.get("season")  # #618: in-season parts alike
    if off:
        coef = off["price"]["coef"]
        priced = off["schedule"]["priced"] if "schedule" in off else got["iv"]
        return {"w0": w0, "hours_priced": _hours(_clip(priced, cut)),
                "cost": sum(round(pricer.stream_cost(g["site"], coef[p["stream"]], _clip(p["iv"], cut)), 2)
                            for p in off["parts"])}
    iv = _clip(intervals, cut)
    h = _hours(iv)
    if rule.get("cost_per_hour") is not None:
        return {"w0": w0, "hours_priced": h, "cost": h * rule["cost_per_hour"]}
    price = got["price"] or {}
    if price.get("coef") and not price.get("partial"):
        # the fault's own kW (a measured share or load: its mean over the whole fault, so the week and the weeks
        # before add up to the whole), at the rates in force in the week
        return {"w0": w0, "hours_priced": h,
                "cost": sum(pricer.stream_cost(g["site"], c, iv) for c in price["coef"].values()) if iv else 0.0}
    price = pricer.per_hour(rule.get("pack_rule"), g["equip"], g["site"], iv) if iv else None
    exact = price.get("exact_per_hour", price.get("cost_per_hour")) if price else None
    return {"w0": w0, "hours_priced": h, "cost": h * exact if exact is not None else (0.0 if not iv else None)}


def _season_fields(sea: dict) -> dict:
    """#618: a cooling fault's parts, priced only while its cooling command reads on, as every page shows them."""
    return {"hours_priced": round(sea["hours_priced"], 3),  # the hours the cost prices, beside it on every page
            "cost_parts": [{"what": p["what"], "hours": round(p["hours"], 3), "cost": p["cost"]} for p in sea["parts"]],
            "season_measured": sea["measured"], **({"season_left": sea["cool_left"]} if sea["cool_left"] else {})}


def _off_fields(off: dict, hours: float) -> dict:
    """#476: a fan-running-when-it-should-be-off row's schedule, hours and parts, as every page shows them."""
    s = off["schedule"]
    out = {"schedule": s["source"], "closed_days": s["closed"]}
    if "parts" in off:
        out.update(hours_priced=round(off["hours_priced"], 3), hours_in_schedule=round(off["hours_in_schedule"], 3),
                   hours_unknown=round(off["hours_unknown"], 3),
                   cost_parts=[{"what": p["what"], "hours": round(p["hours"], 3), "cost": p["cost"]}
                               for p in off["parts"]],
                   season_measured=off["measured"], **({"season_left": off["cool_left"]} if off["cool_left"] else {}))
    if "range" in off:
        out["cost_range"] = [_money(x) for x in off["range"]]
    return out


def _money(x: float) -> float:
    """A cost to the cent; one under half a cent but not nothing keeps two significant figures (review round 2:
    0.004 rounded to a bare 0.00 with nothing to say it was costed). `cost_below_cent` flags it; shown "< 0.01"."""
    r = round(x, 2)
    return r if r or not x else float(f"{x:.2g}")


# A flatline found only when a rule was replayed over stored history (every alarm of it on that equipment marked
# backfilled: it started and ended inside the backfill) is one data-quality note per rule, not a fault per equip:
# a backfill of imported or demo history, often held or interpolated, read as ~20 "Sensor flatlined" faults. A
# flatline still there when the rules loop runs opens a live alarm, and the row is a fault again.
BACKFILL_NOTE_ONLY = frozenset({"sensor_flat"})


def _continues(app, ids: list) -> dict:
    """{alarm id: the id of the period it continues} for the split parts among `ids`."""
    ids = [i for i in ids if i is not None]
    if not ids:
        return {}
    with app.pool.connection() as conn:
        return dict(conn.execute("SELECT id, continues FROM alarms WHERE continues IS NOT NULL AND id IN "
                                 "(SELECT value FROM json_each(?))", (json.dumps(ids),)).fetchall())


def _occurrences(periods: list, links: dict) -> tuple[int, int]:
    """(occurrences, backfilled) of one point's (start, end, backfilled, alarm id) periods. Two periods are one
    occurrence only when the later continues the earlier (a period split where its inputs became valid), or when a
    backfilled one overlaps another (the replay over a span the live pass stored): never across a real clear,
    whose next open may be at the same instant. One is backfilled when the replay found some of it, a part no live
    period covers."""
    periods = sorted(periods, key=lambda x: (x[0], x[1]))
    up = list(range(len(periods)))

    def top(i):
        while up[i] != i:
            up[i] = up[up[i]]
            i = up[i]
        return i
    at = {x[3]: i for i, x in enumerate(periods) if x[3] is not None}
    active: list[int] = []  # the periods still running at this one's start
    for i, (a, _b, bf, aid) in enumerate(periods):
        if links.get(aid) in at:
            up[top(i)] = top(at[links[aid]])
        active = [j for j in active if periods[j][1] > a]
        for j in active:
            if bf or periods[j][2]:
                up[top(i)] = top(j)
        active.append(i)
    chains: dict[int, list] = {}
    for i, x in enumerate(periods):
        chains.setdefault(top(i), []).append(x)
    backfilled = sum(1 for c in chains.values()
                     if any(not _covered(x[:2], [y[:2] for y in c if not y[2]]) for x in c if x[2]))
    return len(chains), backfilled


def _covered(span, spans) -> bool:
    """Whether `span` lies inside the union of `spans`."""
    a, b = span
    for x, y in sorted(spans):
        if x > a:
            return False
        a = max(a, y)
        if a >= b:
            return True
    return False


_SERVING: weakref.WeakKeyDictionary = weakref.WeakKeyDictionary()  # app -> {what: (graph generation, its ids)}


def _serving(app, what: str = "serving") -> set[str]:
    """health_safety.serving (or, `what` "protected", health_safety.protected), read again only when the graph
    changes (#478: the findings list prices on each read)."""
    from baler.single import health_safety as hs

    gen = getattr(app.store, "generation", None)
    got = _SERVING.get(app) or {}
    if gen is not None and what in got and got[what][0] == gen:
        return got[what][1]
    out = getattr(hs, what)(app)
    if gen is not None:
        _SERVING[app] = {**got, what: (gen, out)}
    return out


def _protected(app) -> set[str]:
    """health_safety.protected, cached as _serving: what an energy-saving rule must not judge (covers)."""
    return _serving(app, "protected")


def _accepted(got: dict | None, included: bool) -> dict:
    """#469: what a fault figure says of the faults a person closed as won't fix: in it or left out, and how many."""
    t = (got or {}).get("totals") or {"faults": 0, "hours": 0.0, "cost": None, "currency": None}
    n = t["faults"]
    cost = (f", {t['cost']:,.2f} {t.get('currency') or ''}".rstrip() if t.get("cost") is not None else
            ", " + " and ".join(f"{x:,.2f} {c}" for c, x in t["cost_by_currency"].items()) if t.get("cost_by_currency")
            else "")  # with its currency, as the tile's own figure; several never added
    what = f"{n} fault{'s' if n != 1 else ''}, {t['hours']:,.2f} h{cost}"
    words = ("Faults closed as won't fix (accepted, or set aside as false findings) are "
             + ("included in" if included else "left out of")
             + " these hours and cost: " + (what if n else "none in this range"))
    return {"included": included, "faults": n, "hours": t["hours"], "cost": t.get("cost"),
            "currency": t.get("currency"), "words": words}


def summarize(app, rows: list, start: float, end: float, rules: dict, sites: list | None = None,
              equips: list | None = None, spans: dict | None = None, pricer=None,
              waiting: dict | None = None, backfill_notes: bool = False, windows: dict | None = None,
              week_from: dict | None = None) -> dict:
    """Fault rows from (rule_id, point uri, opened_at, cleared_at, backfilled) intervals, each clipped to
    its site's own range when `spans` ({site: (start, end)}) gives one, else to start..end. `backfill_notes`
    (fault history): a BACKFILL_NOTE_ONLY rule's equipment found only in a backfill is one data-quality note per
    rule, not a row (a replay's preview, where every row is backfilled, lists them all). `windows` (#478: a
    finding's whole fault, faults.priced): {(rule_id, equip): (start, end)}, with (None, equip) for the other rules
    on that equipment; a row of equipment not in it is left out. `week_from` ({(rule_id, equip): w0}): such a
    costed row also carries "week", the part of its cost from w0 on, worked out in the same pass."""
    from baler import haystack_api as ha
    from baler.bacnet_alarms import RULE_ID as CONTROLLER

    ref_of = {u: ha.uri_to_ref(u) for u in dict.fromkeys(r[1] for r in rows)}  # each point's id, worked out once
    point_ids = list(dict.fromkeys(ref_of.values()))
    points = _records(app, point_ids)

    def ref(rec, tag):
        return getattr(rec.get(tag), "id", None) if rec else None
    owners = {pid: (ref(points.get(pid), "equipRef"), ref(points.get(pid), "siteRef")) for pid in point_ids}
    names = {k: str(r.get("dis") or k) for k, r in _records(
        app, list({x for e, s in owners.values() for x in (e, s) if x})).items()}

    groups: dict[tuple, dict] = {}
    for rule_id, uri, opened, cleared, backfilled, *period in rows:  # period: the alarm's id, when it is one
        pid = ref_of[uri]
        equip, site = owners.get(pid, (None, None))
        if (sites and site not in sites) or (equips and equip not in equips):
            continue
        s0, e0 = (spans or {}).get(site, (start, end))
        if windows is not None:
            w = windows.get((rule_id, equip)) or windows.get((None, equip))
            if w is None:
                continue
            s0, e0 = w
        a, b = max(opened, s0), min(cleared if cleared is not None else e0, e0)
        if b <= a:  # nothing of it inside the range (QA B7: a future range had an open fault of -239.851 h)
            continue
        g = groups.setdefault((rule_id, equip or pid), {
            "rule_id": rule_id, "equip": equip, "site": site, "points": set(), "spans": [], "occurrences": 0,
            "open": False, "backfilled": 0, "open_periods": [], "by_point": {}})
        if cleared is None and period:
            g["open_periods"].append(period[0])
        g["points"].add(pid)
        g["by_point"].setdefault(pid, []).append((a, b, bool(backfilled), period[0] if period else None))
        g["open"] = g["open"] or cleared is None
        g["spans"].append((a, b))
        # when the period really began, whatever the window: its stored row (the chain it is in: _real_starts)
        g.setdefault("real", []).append((opened, cleared, period[0] if period else None))
    # each fault span once (_occurrences): one point's periods are one occurrence only across a split or a backfill
    # over live time; a real clear and a new open are two, even at the same instant
    links = _continues(app, [x[3] for g in groups.values() for ps in g["by_point"].values() for x in ps])
    for g in groups.values():
        for spans_of in g.pop("by_point").values():
            n, bf = _occurrences(spans_of, links)
            g["occurrences"] += n
            g["backfilled"] += bf

    from baler.single import fault_cost
    from baler.single import health_safety as hs

    pricer = pricer or fault_cost.Pricer(app)
    out = []
    serving = _protected(app) if groups else set()  # a unit, or a point with no unit under a clinical site
    withheld = undecided = 0
    gate: dict = {}  # rule_id: the not-judged reason it gives on such equipment, or None (the stored decision)
    dq: dict = {}  # rule_id: the flatlines found only in a rule's replay over stored history (one note each)
    try:  # #476 review M4: every fan fault's occupancy and command readings, read together (a failure: one by one)
        wants = []
        for (rule_id, _k), g in groups.items():
            pr = (rules.get(rule_id) or {}).get("pack_rule")
            if (pr in fault_cost.OFF_SCHEDULE or pr in fault_cost.COOL_SEASON) and g["equip"] and g["spans"]:
                a, b = min(x for x, _y in g["spans"]), max(y for _x, y in g["spans"])
                flts = ((fault_cost.OCCUPANCY, *(f for f, _w in fault_cost.SEASON.values()))
                        if pr in fault_cost.OFF_SCHEDULE else (fault_cost.SEASON["cool"][0],))
                for flt in flts:
                    wants += [(p, a, b) for p in pricer._equip_points(g["equip"], flt)]
        pricer.prefetch(wants)
    except Exception:  # each fault reads its own then, and one that fails is priced "could not be priced"
        log.warning("could not read the fan faults' readings together", exc_info=True)
    for (rule_id, key), g in groups.items():
        rule = rules.get(rule_id) or {}
        if backfill_notes and rule.get("pack_rule") in BACKFILL_NOTE_ONLY and g["backfilled"] == g["occurrences"]:
            n = dq.setdefault(rule_id, {"rule_id": rule_id, "rule": rule.get("name") or rule_id, "points": set(),
                                        "equips": set(), "sites": set()})
            n["points"] |= g["points"]
            n["equips"].add(g["equip"] or key)
            n["sites"].add(g["site"])
            continue
        # equipment serving a clinical, lab or collection space, or a point of no unit whose site is one
        safety = hs.covers(serving, None, g["equip"], g["site"]) or any(hs.covers(serving, p) for p in g["points"])
        if safety and rule_id not in gate:
            gate[rule_id] = hs.withheld(app, rule)  # read only: no candidate code runs here (round 7 review, H-D)
        if safety and gate[rule_id] is not None:  # a pack rule, a copy of its code, a starter template, or undecided
            withheld += 1  # no energy-saving advice there, even from stored history (health_safety)
            undecided += gate[rule_id] != hs.REASON  # not judged: its health and safety check is undecided
            continue
        intervals = _merge(g["spans"])
        assert all(b > a for a, b in intervals), f"a fault interval of negative or no length: {intervals}"
        hours = sum(b - a for a, b in intervals) / 3600
        try:
            got = _price(pricer, rule, g, intervals, hours, safety)
        except Exception:  # #476 review H1: one fault that can't be priced never breaks a page
            log.warning("could not price %s on %s", rule_id, g["equip"], exc_info=True)
            got = {"cph": None, "exact": None, "price": {"cost_per_hour": None, "basis": None, "currency": (
                pricer.tariff(g["site"]).get("currency") or None) if g["site"] else None,
                "not_costed": "could not be priced"}, "iv": intervals, "off": None,  # the reason: in the log
                "cost": None}
        cph, exact, price, priced_iv, off = got["cph"], got["exact"], got["price"], got["iv"], got["off"]
        hours_priced = sum(b - a for a, b in priced_iv) / 3600
        cost_exact = got["cost"] if got["cost"] is not None else (hours_priced * exact if exact is not None else None)
        point_dis = str((points.get(key) or {}).get("dis") or key)
        w0 = (week_from or {}).get((rule_id, g["equip"]))
        week = _week_part(pricer, rule, g, intervals, got, w0) if w0 is not None and cost_exact is not None else None
        out.append({"rule_id": rule_id, "rule": rule.get("name") or ("Controller alarm" if rule_id == CONTROLLER
                                                                     else rule_id),
                    "severity": rule.get("severity"), "equip": g["equip"],
                    "equip_dis": names.get(g["equip"], g["equip"]) if g["equip"] else point_dis,
                    "site": g["site"], "site_dis": names.get(g["site"], g["site"]) if g["site"] else None,
                    "points": len(g["points"]), "point_ids": sorted(g["points"])[:20],
                    # QA B9: an override on its points changed; until the next pass judges them again (all its
                    # points, not only the 20 listed)
                    "rejudging": _rejudging_says(len((waiting or {}).get(rule_id, set()) & g["points"])),
                    "evidence": evidence_kind(rule.get("code")),
                    "occurrences": g["occurrences"], "open": g["open"], "open_periods": g["open_periods"][:50],
                    "backfilled": g["backfilled"],
                    "hours": round(hours, 3), "cost": _money(cost_exact) if cost_exact is not None else None,
                    "cost_below_cent": cost_exact is not None and 0 < abs(cost_exact) < 0.005,
                    # #476: a fault of running when it should be off counts only its hours outside the schedule
                    **(_off_fields(off, hours) if off else {}),
                    **(_season_fields(got["season"]) if got.get("season") else {}),
                    **({"left_out": price["left_out"]} if (price or {}).get("left_out") else {}),
                    "cost_per_hour": cph, "exact_per_hour": exact, "cost_basis": price["basis"] if price else None,
                    # QA B8: null is "not costed", with why; it is never shown or added as 0
                    "not_costed": None if cph is not None or safety else (price or {}).get("not_costed") or
                    "no cost model for this rule: set a cost per hour on the rule to cost it",
                    # health and safety first: listed above energy, never priced (health_safety)
                    "finding_class": hs.CLASS if safety else "energy",
                    # no cost model (a controller's alarm, a rule a person wrote) still has its site's
                    # currency, so a cost set on it later and the row's totals agree (portfolio audit 1)
                    "currency": price["currency"] if price else ((pricer.tariff(g["site"]).get("currency") or None)
                                                                 if g["site"] else None),
                    # review M6: a stream the tariff has no rate for is left out of the cost: said on the row
                    "partial": (price or {}).get("partial") if cph is not None else None,
                    "intervals": [[round(a), round(b)] for a, b in intervals],
                    "_iv": priced_iv, "_exact": cost_exact, **({"_week": week} if week else {}),
                    "_real": g.get("real", []),
                    "_streams": got.get("streams") if rule.get("cost_per_hour") is None and not safety
                    and cost_exact is not None else None})
    _real_starts(app, out)
    _count_streams_once(out, pricer)
    out.sort(key=lambda r: (r["finding_class"] != hs.CLASS, -(r["cost"] or 0), -r["hours"], r["rule"],
                            str(r["equip_dis"])))

    def priced(r) -> bool:  # a row the cost totals answer for: not a health and safety finding
        return r["finding_class"] != hs.CLASS

    def money(rows) -> dict:
        """cost and currency over rows; in several currencies, each totalled on its own and never added
        (QA B11): cost None, cost_by_currency {currency: total}."""
        by: dict = {}
        for r in rows:
            if r["cost"] is not None:
                cur = r.get("currency") or "unknown"  # a cost set on a rule at a site with no tariff: no currency
                by[cur] = by.get(cur, 0.0) + r["cost"]
        # summed unrounded, then to the cent, or two significant figures under half a cent (round-3 review: a
        # 0.0033 total rounded to 0.0 and every total, the header, the tile and the reports said "0.00")
        below = any(0 < abs(x) < 0.005 for x in by.values())
        by = {c: _money(x) for c, x in by.items()}
        if len(by) > 1:
            return {"cost": None, "currency": "mixed", "cost_by_currency": dict(sorted(by.items())),
                    "cost_below_cent": below}
        cur = next(iter(by), None)
        return {"cost": next(iter(by.values()), None), "currency": None if cur == "unknown" else cur,
                "cost_by_currency": None, "cost_below_cent": below}

    def roll(key, label):
        acc: dict = {}
        for r in out:
            a = acc.setdefault(r[key], {key: r[key], label: r[label], "faults": 0, "hours": 0.0,
                                        "hours_not_costed": 0.0, "health_and_safety": 0, "_rows": []})
            a["faults"] += 1
            a["health_and_safety"] += not priced(r)
            a["hours"] = round(a["hours"] + r["hours"], 3)
            a["_rows"].append(r)
            if r["cost"] is None and priced(r):
                a["hours_not_costed"] = round(a["hours_not_costed"] + r["hours"], 3)
        rolled = [{**{k: v for k, v in a.items() if k != "_rows"}, **money(a["_rows"])} for a in acc.values()]
        return sorted(rolled, key=lambda a: (-a["health_and_safety"], -(a["cost"] or 0), -a["hours"]))
    tm = money(out)
    ranged: dict = {}  # #476 review M5: faults with a cost range are left out of the total, and the total says so
    for r in out:
        if r["cost"] is None and r.get("cost_range"):
            x = ranged.setdefault(r.get("currency") or "", {"faults": 0, "low": 0.0, "high": 0.0})
            x["faults"] += 1
            x["low"] = _money(x["low"] + r["cost_range"][0])
            x["high"] = _money(x["high"] + r["cost_range"][1])
    notes = [{"rule_id": n["rule_id"], "rule": n["rule"], "points": len(n["points"]), "equips": len(n["equips"]),
              "sites": len(n["sites"] - {None}), "kind": "data quality",
              "says": f"{len(n['points'])} sensor{'s' if len(n['points']) != 1 else ''} on {len(n['equips'])} "
                      f"equipment held one value in stored history the rule was replayed over (backfilled): a "
                      f"data-quality note, not live faults; a sensor found flatlined live is a fault"}
             for n in dq.values()]
    return {"start": start, "end": end, "rows": out, "data_quality": notes,
            "by_site": roll("site", "site_dis"), "by_rule": roll("rule_id", "rule"),
            "totals": {"faults": len(out), "hours": round(sum(r["hours"] for r in out), 3),
                       "currency": tm["currency"], "cost": tm["cost"], "cost_by_currency": tm["cost_by_currency"],
                       "cost_below_cent": tm["cost_below_cent"],
                       # what the cost total leaves out: faults with no cost basis, by count and hours
                       "faults_not_costed": sum(r["cost"] is None and priced(r) and not r.get("cost_range")
                                                for r in out),
                       # and those with a cost range (no occupancy data for some of their hours), left out too
                       "cost_ranges": dict(sorted(ranged.items())) or None,
                       "cost_ranges_says": "; ".join(
                           f"plus {x['faults']} with a cost range, {x['low']:,.2f} to {x['high']:,.2f} {c}".rstrip()
                           for c, x in sorted(ranged.items())) or None,
                       # health and safety findings (no cost by design), and energy-saving findings withheld from
                       # equipment serving a clinical, lab or collection space
                       "health_and_safety": sum(not priced(r) for r in out), "energy_withheld_for_safety": withheld,
                       # of those, from a rule whose health and safety check is undecided (not judged there)
                       "withheld_hs_undecided": undecided,
                       # flatlines found only in a backfill: one data-quality note per rule, not faults
                       "data_quality_notes": len(notes),
                       # review M6: faults costed without one of their energy streams (no rate for it)
                       "faults_partly_costed": sum(bool(r.get("partial")) for r in out),
                       "faults_counted_elsewhere": sum(bool(r.get("cost_counted_elsewhere")) for r in out),
                       "hours_not_costed": round(sum(r["hours"] for r in out if r["cost"] is None and priced(r)
                                                     and not r.get("cost_range")), 3)}}


def priced(app, keys: list[tuple], pricer=None, points: set | None = None, week_from: dict | None = None) -> dict:
    """#478: what each fault cost over its own period, priced by the one function every cost page reads (summarize,
    as fault history and the dashboard's faults tile price it). keys: [(rule_id, equip ref, start, end)]; the
    answer {(rule_id, equip): fault history's row for that rule and equipment over start..end, or None when no fault
    period of it is stored there}. The other rules' faults on the same equipment are read too, so a stream two faults
    share is counted once, as fault history counts it. One read of the alarms for the whole list, not one a row.
    points: the URIs of those equipments' points, when the caller knows them (only their alarms are read).
    week_from ({(rule_id, equip): w0}): each such costed row also carries "week" {"cost", "hours_priced"}, the part
    of its cost from w0 on (#476 review H4: its past week), from the same pass."""
    if not keys:
        return {}
    windows: dict = {}
    for rid, eq, a, b in keys:
        windows[(rid, eq)] = (a, b)
        w = windows.get((None, eq))
        windows[(None, eq)] = (min(a, w[0]), max(b, w[1])) if w else (a, b)
    lo, hi = min(k[2] for k in keys), max(k[3] for k in keys)
    with app.pool.connection() as conn:  # as history() reads them: a connector down is no equipment fault
        rows = conn.execute("SELECT rule_id, point_uri, opened_at, cleared_at, backfilled, id FROM alarms "
                            "WHERE opened_at < ? AND (cleared_at IS NULL OR cleared_at > ?) AND rule_id NOT LIKE "
                            "'connector:%' AND (? IS NULL OR point_uri IN (SELECT value FROM json_each(?)))",
                            (hi, lo, None if points is None else 1, json.dumps(sorted(points or ())))).fetchall()
    got = summarize(app, rows, lo, hi, rules_and_calcs(app, {r[0] for r in rows}), equips=sorted({k[1] for k in keys}),
                    windows=windows, pricer=pricer, backfill_notes=True, week_from=week_from)
    by = {(r["rule_id"], r["equip"]): r for r in got["rows"]}
    return {(k[0], k[1]): by.get((k[0], k[1])) for k in keys}


_CHAINS = """
WITH RECURSIVE pe(uri, eq) AS (SELECT key, value FROM json_each(?)),
seed(id, eq) AS (SELECT json_extract(value, '$[0]'), json_extract(value, '$[1]') FROM json_each(?)),
ch(id, rid, eq, o, c, cont) AS (
    SELECT a.id, a.rule_id, s.eq, a.opened_at, a.cleared_at, a.continues FROM seed s JOIN alarms a ON a.id = s.id
    UNION
    SELECT p.id, p.rule_id, ch.eq, p.opened_at, p.cleared_at, p.continues FROM ch JOIN alarms p
        ON p.rule_id = ch.rid AND p.opened_at < ch.o AND (p.cleared_at IS NULL OR p.cleared_at >= ch.o)
        JOIN pe ON pe.uri = p.point_uri AND pe.eq = ch.eq
    UNION
    SELECT p.id, p.rule_id, ch.eq, p.opened_at, p.cleared_at, p.continues FROM ch JOIN alarms p ON p.id = ch.cont)
SELECT rid, eq, o, c FROM ch"""


def _real_starts(app, rows: list[dict]) -> None:
    """Each row that may share a stream with another fault on its equipment gets _starts [(start, end, start)]:
    its fault's periods as stored, never as a window clips or filters them, so a fault ties the same priced alone,
    in a list or over any range (#478). A period runs back through every alarm of the rule on any point of that
    equipment that it touches or overlaps, and through the period a split part `continues`, even one that ended
    before the window; it began at the earliest opening among them. One read for the whole page."""
    by: dict = {}
    for r in rows:
        if r.get("_streams") and r["equip"] and r["cost"] is not None:
            by.setdefault(r["equip"], []).append(r)
    by = {e: rs for e, rs in by.items() if len(rs) > 1}
    if not by:
        return
    from baler import haystack_api as ha
    from baler.single import fault_dates

    pts = fault_dates._by_equip(app)
    pe = {u: e for e in by for u in pts.get(ha.ref_to_uri(e), ())}
    seed = [[i, r["equip"]] for rs in by.values() for r in rs for _o, _c, i in r["_real"] if i is not None]
    got: dict = {}
    if seed:
        with app.pool.connection() as conn:
            for rid, eq, o, c in conn.execute(_CHAINS, (json.dumps(pe), json.dumps(seed))):
                got.setdefault((rid, eq), []).append((o, c))
    for rs in by.values():
        for r in rs:
            spans = got.get((r["rule_id"], r["equip"]), []) + [(o, c) for o, c, i in r["_real"] if i is None]
            r["_starts"] = [(x, y, x) for x, y in _merge([(o, math.inf if c is None else c) for o, c in spans])]


def _count_streams_once(rows: list[dict], pricer=None) -> None:
    """Faults on the same equipment at the same time that cost the same energy stream (its cooling, its fan)
    count that stream once (rule-engine audit): a discharge temperature off setpoint, a missed economizer and a
    saturated coil on one AHU each priced a share of its cooling, and added up to more than all of it. At each
    moment each stream is charged to the fault then open that costs it the most kW; of equals, to the one in
    fault since earlier (when the period that moment is in really began: its earliest alarm's opening, never the
    edge of the window or of a stream's own spans, so a fault costs the same priced alone, in a list or in any
    range holding its period), then by rule id, so the same every read. The
    others' cost leaves that time out and says under which fault it is counted (cost_shared_with). A cost a person
    set on a rule is theirs and is not shared. Rows are changed in place; the working fields are removed. Each
    stretch is charged at the rate in force in it (pricer.stream_cost; #476 review M1: not the fault's mean rate
    over all its hours, another fault's peak hours among them). _streams: {stream: (kW, rate kind, its own spans or
    None: the row's _iv)}. A row's _week (summarize's week_from) gets the same sharing over the stretches from its
    w0 on, and becomes its "week" {"cost", "hours_priced"}."""
    by: dict = {}
    for r in rows:
        if r.get("_streams") and r["equip"] and r["cost"] is not None:
            by.setdefault(r["equip"], []).append(r)
    for rs in by.values():
        if len(rs) < 2:
            continue

        def ivs(r, stream):
            own = r["_streams"][stream][2]
            return r["_iv"] if own is None else own

        def since(r, t):  # when the fault period t is in really began (its stream's spans lie inside its periods)
            return next((s for x, y, s in r.get("_starts") or () if x <= t <= y), t)
        cuts = sorted({x for r in rs for st in r["_streams"] for a, b in ivs(r, st) for x in (a, b)}
                      | {r["_week"]["w0"] for r in rs if r.get("_week")})
        charged = {id(r): 0.0 for r in rs}
        charged_w = {id(r): 0.0 for r in rs}  # from the row's own w0 on
        shared: dict = {id(r): set() for r in rs}
        shared_w = {id(r): False for r in rs}
        shared_s = {id(r): 0.0 for r in rs}
        for a, b in itertools.pairwise(cuts):
            mid = (a + b) / 2
            elsewhere = set()
            live = {st: [r for r in rs if st in r["_streams"] and any(x <= mid < y for x, y in ivs(r, st))]
                    for st in {st for r in rs for st in r["_streams"]}}
            for stream, have in live.items():
                if not have:
                    continue
                # the most kW; of equals, the one in fault since earlier: when its fault period really began, the
                # same whatever window or list it is priced in (then the rule id: the same every read)
                top = max(have, key=lambda r: (r["_streams"][stream][0], -since(r, mid), r["rule_id"]))
                c = top["_streams"][stream]
                x = pricer.stream_cost(top["site"], c[:2], [[a, b]]) if pricer else c[0] * (b - a) / 3600
                charged[id(top)] += x
                if top.get("_week") and a >= top["_week"]["w0"]:
                    charged_w[id(top)] += x
                for r in have:
                    if r is not top:
                        shared[id(r)].add(top["rule"])
                        elsewhere.add(id(r))
                        shared_w[id(r)] = shared_w[id(r)] or bool(r.get("_week") and a >= r["_week"]["w0"])
            for k in elsewhere:
                shared_s[k] += b - a
        for r in rs:
            if shared[id(r)]:
                r["cost"] = _money(charged[id(r)])
                r["cost_below_cent"] = 0 < abs(charged[id(r)]) < 0.005
                r["cost_shared_with"] = sorted(shared[id(r)])
                # review M7: the hours its energy is counted under another fault; a row whose whole cost is
                # counted there shows that, never a bare 0.00
                r["cost_shared_hours"] = round(min(shared_s[id(r)] / 3600, r["hours"]), 3)
                r["cost_counted_elsewhere"] = charged[id(r)] == 0
            if shared_w[id(r)]:
                r["_week"]["cost"] = charged_w[id(r)]
    for r in rows:
        w = r.pop("_week", None)
        if w:
            r["week"] = {"cost": _money(w["cost"]) if w["cost"] is not None else None,
                         "hours_priced": w["hours_priced"]}
        r.pop("_iv", None)
        r.pop("_streams", None)
        r.pop("_exact", None)
        r.pop("_starts", None)
        r.pop("_real", None)


def not_judged(app, start: float | None, end: float | None) -> list[dict]:
    """The fault rules (periods calcs) with time in [start, end) they could not judge because a step raised
    (calc_failed): "we don't know" there, not "no fault". [{"calc", "name", "spans", "steps", "message"}]"""
    from baler.single import calc_failed

    out = []
    with app.pool.connection() as conn:
        for cid, name, version in conn.execute("SELECT id, name, version FROM calcs WHERE shape = 'periods' "
                                               "ORDER BY name").fetchall():
            sp = calc_failed.spans(conn, cid, version, False, start, end, kind=calc_failed.ERROR)
            if sp:
                out.append({"calc": cid, "name": name, "spans": len(sp), "steps": sum(x["steps"] for x in sp),
                            "message": sp[-1]["error"], "from": sp[0]["from"], "to": sp[-1]["to"],
                            "span_ids": [x["id"] for x in sp][:50]})
    return out


def _mark_muted(app, rows: list[dict]) -> None:
    """A fault row whose open period is muted now says so (calculations design A): who muted it, until when, why.
    Matched on the period: a past period of the same rule and point, closed, is not muted."""
    from baler.single import mutes

    muted = mutes.active(app)
    for row in rows:
        hit = [muted[p] for p in row.get("open_periods") or [] if p in muted]
        if hit:
            row["muted"] = hit[0]


def register(app) -> None:
    from baler import hisquery
    from baler.single import access
    from baler.single.app import require, send_json

    @app.route("GET", "/faults")
    def get_faults(h, app, path, query, body):
        claims = require(h, app)
        if not claims:
            return
        sc = access.scope(app, claims)

        def arg(k):
            v = (query.get(k) or [""])[0]
            return [x for x in v.split(",") if x] or None
        try:
            from urllib.parse import parse_qs, urlsplit

            given = parse_qs(urlsplit(h.path).query, keep_blank_values=True).get("range")  # the app drops blanks
            rng = given[0] if given else "pastWeek"
            if not rng.strip():  # QA regression 9: range= read as a week; hisRead says so
                raise hisquery.HisQueryError("range is empty: give one (today, pastWeek, 2026-12, a date..date), "
                                             "or leave range out for the past week")
            try:
                sites, equips = access.narrow_sites(sc, arg("sites")), access.narrow_records(sc, arg("equips"))
            except access.NotFound as exc:
                send_json(h, 404, {"error": str(exc)})
                return
            got = public(history(app, rng, sites, equips, scope=sc))
            got["not_judged"] = not_judged(app, got.get("start_ts"), got.get("end_ts"))
            if access.limited(sc):  # which calcs couldn't judge, not what they failed on (it may name a target)
                got["not_judged"] = [{k: v for k, v in x.items() if k not in ("message", "span_ids")}
                                     for x in got["not_judged"]]
            _mark_muted(app, got.get("rows") or [])
            from baler.single import findings

            findings.mark_held(app, got.get("rows") or [], got.get("end_ts"))  # #472: the finding's words, the end
            from baler.single import fault_validity

            # the stored flag: a fault judged on stale (or undecided) inputs is said so, not a building fault
            fault_validity.mark_rows(app, got.get("rows") or [], got["start_ts"], got["end_ts"])
            send_json(h, 200, got)
        except hisquery.HisQueryError as exc:
            send_json(h, 400, {"error": str(exc)})
