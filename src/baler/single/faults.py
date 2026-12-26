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
import weakref

from baler.single import ranges

UNKNOWN = "(no equip)"


def _merge(spans: list[tuple[float, float]]) -> list[list[float]]:
    out: list[list[float]] = []
    for a, b in sorted(spans):
        if out and a <= out[-1][1]:
            out[-1][1] = max(out[-1][1], b)
        else:
            out.append([a, b])
    return out


def _records(app, ids: list[str]) -> dict[str, dict]:
    import openhay as oh

    if not ids:
        return {}
    recs = app.backend.read_ids([oh.Ref(i) for i in ids])
    return {r["id"].id: r for r in recs if r}


def history(app, rng: str = "pastWeek", sites: list | None = None, equips: list | None = None, scope=None) -> dict:
    resolved = ranges.resolve_sites(app, rng, sites)
    start, end = resolved["start"], resolved["end"]
    spans = {sid: (x["start"], x["end"]) for sid, x in resolved["sites"].items()}
    with app.pool.connection() as conn:
        # a connector down is no equipment fault (connector_alarms): the alarm list has it, fault history not
        rows = conn.execute("SELECT rule_id, point_uri, opened_at, cleared_at, backfilled, id FROM alarms "
                            "WHERE opened_at < ? AND (cleared_at IS NULL OR cleared_at > ?) AND rule_id NOT LIKE "
                            "'connector:%'", (end, start)).fetchall()
    out = summarize(app, rows, start, end, rules_and_calcs(app), sites, equips, spans, waiting=rejudging(app),
                    backfill_notes=True)
    out["judgement"] = judgement(app, out["rows"], sites, equips, scope)
    for s in out["by_site"]:  # a site's equipment that couldn't be judged, beside its faults
        j = out["judgement"]["by_site"].get(s["site"]) or {}
        s.update(not_judged=j.get("not_judged", 0), judged_clean=j.get("clean", 0),
                 not_applicable=j.get("not_applicable", 0),
                 points_not_judged=j.get("points_not_judged", 0))
    return out | {"range": rng, "resolved": resolved}


def _says(e: dict) -> str:
    from baler.single.health_safety import text

    bits = [f"{text(x['reason'])} ({', '.join(x['rules'])})" for x in e["not_judged"]]
    bits += [f"{x['reason']} ({', '.join(x['rules'])})" for x in e.get("not_applicable") or []]
    if e["faults"]:
        bits.insert(0, f"{e['faults']} fault{'s' if e['faults'] != 1 else ''}")
    elif e["judged_rules"]:
        bits.append(f"judged by {e['judged_rules']} rule{'s' if e['judged_rules'] != 1 else ''}, no fault"
                    if e["not_judged"] else "judged, no fault")
    return "; ".join(bits)


def _insufficient(app) -> dict[str, dict[str, set[str]]]:
    """rule_packs.insufficient over the enabled pack rules (a moved rule: its calc's on/off)."""
    from baler.single import rule_packs

    with app.pool.connection() as conn:
        rules = [{"name": n, "pack_rule": k, "filter": f, "enabled": True} for n, k, f in conn.execute(
            "SELECT r.name, r.pack_rule, r.filter FROM rules r LEFT JOIN calcs c ON c.id = r.calc_id "
            "WHERE r.pack_rule IS NOT NULL AND CASE WHEN r.calc_id IS NULL THEN r.enabled ELSE c.enabled END = 1"
        ).fetchall()]
    return rule_packs.insufficient(app, rules) if rules else {}


def _missed_rules(app, eq: dict, recs: dict, ref, sites, equips, scope, names: dict):
    """(unit entry, reason, rule name, unit_health code) for each unit a rule could not check as of now, by
    unit_health's one reading (rules(): Rule.whole, which holds Rule.failed: switched_off_after_failure, rule_failed,
    filter_unreadable, rule_stale, rule_never_ran, catching_up; and Rule.unchecked: target_unchecked for the targets
    it lists), adding the unit's entry to `eq` when no rule's last word put it there. A rule whose targets can't be
    told may apply to any: every unit listed. Its targets are points or equipment, as unit_health reads them."""
    import time as _t

    from baler import haystack_api as ha
    from baler.single import unit_health

    out_rules = []  # (rule, {target: (code, words)} or None: every unit listed)
    for r in unit_health.rules(app, _t.time()):
        if r.off:
            continue
        if r.whole:
            out_rules.append((r, None if r.targets is None else dict.fromkeys(r.targets, r.whole)))
        elif r.unchecked:
            miss = {t: ("target_unchecked", why) for t, (_at, why) in r.unchecked.items()
                    if r.targets is None or t in r.targets}
            if miss:
                out_rules.append((r, miss))
    if not out_rules:
        return []
    refs = list(dict.fromkeys(ha.uri_to_ref(t) for _r, m in out_rules for t in (m or ())))
    more = _records(app, [p for p in refs if p not in recs])
    allrecs = {**recs, **more}
    sids = {ref(x, "siteRef") for x in more.values()} - set(names) - {None}
    names.update({k: str(x.get("dis") or k) for k, x in _records(app, list(sids)).items()})
    out = []
    for r, miss in out_rules:
        if miss is None:
            code, words = r.whole
            out += [(e, f"{words[:1].upper()}{words[1:]}", r.name, code) for e in eq.values()]
            continue
        for t, (code, words) in miss.items():
            why = f"{words[:1].upper()}{words[1:]}"
            pid = ha.uri_to_ref(t)
            rec = allrecs.get(pid)
            if rec is None:
                continue
            equip = pid if "equip" in rec else ref(rec, "equipRef")
            site = ref(rec, "siteRef")
            if (sites and site not in sites) or (equips and equip not in equips) or (
                    scope is not None and not scope.allows(t)):
                continue
            key = equip or pid
            if key not in eq:
                dis = allrecs.get(equip) or _records(app, [equip]).get(equip) if equip else rec
                eq[key] = {"equip": equip, "equip_dis": str((dis or {}).get("dis") or key), "site": site,
                           "site_dis": names.get(site, site) if site else None, "_judged": set(), "_nj": {}}
            out.append((eq[key], why, r.name, code))
    return out


def judgement(app, rows: list, sites: list | None = None, equips: list | None = None, scope=None) -> dict:
    """What the rules said about each equipment at their last run, beside its faults in the range: {"equips":
    [{equip, equip_dis, site, site_dis, state, faults, judged_rules, not_judged: [{reason, rules, detail}],
    says}], "by_site": {site: {clean, not_judged, fault}}, "not_judged", "clean"}. state: "fault" (faults in the
    range), "not_judged" (a rule could not judge it now, and no fault), "clean" (judged, no fault)."""
    from baler import haystack_api as ha
    from baler.single import alarms

    js = [j for j in alarms.judgement(app) if scope is None or scope.allows(j["point_uri"])]
    pids = list(dict.fromkeys(ha.uri_to_ref(j["point_uri"]) for j in js))
    recs = _records(app, pids)

    def ref(rec, tag):
        return getattr(rec.get(tag), "id", None) if rec else None
    names = {k: str(r.get("dis") or k) for k, r in _records(
        app, list({x for p in pids for x in (ref(recs.get(p), "equipRef"), ref(recs.get(p), "siteRef")) if x})).items()}
    eq: dict = {}
    nj_points: dict = {}  # site: the points some rule could not judge now
    for j in js:
        pid = ha.uri_to_ref(j["point_uri"])
        equip, site = ref(recs.get(pid), "equipRef"), ref(recs.get(pid), "siteRef")
        if (sites and site not in sites) or (equips and equip not in equips):
            continue
        key = equip or pid
        e = eq.setdefault(key, {"equip": equip, "equip_dis": names.get(equip) if equip else
                                str((recs.get(pid) or {}).get("dis") or pid), "site": site,
                                "site_dis": names.get(site, site) if site else None, "_judged": set(), "_nj": {}})
        if j["judged"]:
            e["_judged"].add(j["rule"])
        else:
            nj_points.setdefault(site, set()).add(pid)
            x = e["_nj"].setdefault(j["reason"] or "an input unknown", {"rules": set(), "detail": j["detail"]})
            x["rules"].add(j["rule"])
    # a unit lacking the points a rule needs (no target point at all, or none of the setpoint/valve it reads
    # beside one) was never tried by it: "not judged: insufficient points (<which>)", never clean (CX-1)
    short = _insufficient(app)
    if short:
        srecs = _records(app, [e for e in short if e not in eq])
        for sid in {ref(r, "siteRef") for r in srecs.values()} - set(names) - {None}:
            names.update({k: str(r.get("dis") or k) for k, r in _records(app, [sid]).items()})
        for equip, whys in short.items():
            recs_e = rec = srecs.get(equip)
            if equip in eq:
                e = eq[equip]
            else:
                site = ref(recs_e, "siteRef")
                if rec is None or (sites and site not in sites) or (equips and equip not in equips) or (
                        scope is not None and not scope.allows(ha.ref_to_uri(equip))):
                    continue
                e = eq.setdefault(equip, {"equip": equip, "equip_dis": str(rec.get("dis") or equip), "site": site,
                                          "site_dis": names.get(site, site) if site else None, "_judged": set(),
                                          "_nj": {}})
            for why, rules in whys.items():
                # an optional component the unit may not have: not applicable, counted apart from not judged
                into = e.setdefault("_na", {}) if why.startswith("not applicable") else e["_nj"]
                into.setdefault(why, {"rules": set(), "detail": None})["rules"].update(rules)
            short_rules = {r for w, v in whys.items() if not w.startswith("not applicable") for r in v}
            if short_rules:
                e["insufficient"] = sorted(short_rules)
    # a rule that could not check a unit as of now (unit_health, the one definition, #403): failed, switched off
    # after failing, a filter that can't be read, stale, never ran, catching up, or a target it could not check now.
    # Its last words on its points may be missing above or old (a switched-off calc's are left out of
    # alarms.judgement), so without this a unit it covers read "clean" on what the other rules said
    for e, why, rule, code in _missed_rules(app, eq, recs, ref, sites, equips, scope, names):
        e["_nj"].setdefault(why, {"rules": set(), "detail": None, "code": code})["rules"].add(rule)
    faults: dict = {}
    for r in rows:
        k = r["equip"] or (r["point_ids"][0] if r.get("point_ids") else None)
        faults[k] = faults.get(k, 0) + 1
    out, by_site = [], {}
    for key, e in eq.items():
        nj = [{"reason": k, "rules": sorted(v["rules"]), "detail": v["detail"], **({"code": v["code"]} if v.get("code") else {})}
              for k, v in sorted(e.pop("_nj").items())]
        na = [{"reason": k, "rules": sorted(v["rules"])} for k, v in sorted(e.pop("_na", {}).items())]
        judged = e.pop("_judged") - {r for x in nj + na for r in x["rules"]}
        e.update(faults=faults.get(key, 0), judged_rules=len(judged), not_judged=nj, not_applicable=na)
        # never clean when a rule was not applicable to it: what it doesn't have was not judged either
        e["state"] = "fault" if e["faults"] else "not_judged" if nj else "not_applicable" if na else "clean"
        # its health in words with the rules that could not check it (#403: every statement of a unit's health names
        # them): "words" as unit_health states it, the same text as "says"
        e["says"] = e["words"] = _says(e)
        out.append(e)
        b = by_site.setdefault(e["site"], {"site_dis": e["site_dis"], "clean": 0, "not_judged": 0, "fault": 0,
                                           "not_applicable": 0, "points_not_judged": len(nj_points.get(e["site"], ())),
                                           "units_insufficient": 0, "units_not_applicable": 0})
        b[e["state"]] += 1
        b["units_insufficient"] += bool(e.get("insufficient"))
        b["units_not_applicable"] += bool(na)
        if nj and e["state"] == "fault":
            b["not_judged"] += 1  # its faults show; what a rule couldn't judge on it is counted too
    order = {"not_judged": 0, "fault": 1, "not_applicable": 2, "clean": 3}
    out.sort(key=lambda e: (order[e["state"]], str(e["site_dis"]), str(e["equip_dis"])))
    return {"equips": out, "by_site": by_site, "not_judged": sum(1 for e in out if e["not_judged"]),
            "points_not_judged": sum(len(v) for v in nj_points.values()),
            "units_insufficient": sum(1 for e in out if e.get("insufficient")),
            "units_not_applicable": sum(1 for e in out if e["not_applicable"]),
            "clean": sum(1 for e in out if e["state"] == "clean")}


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

def rules_and_calcs(app) -> dict:
    """Every fault source by its alarms' rule_id: the rules, and each periods calc's current version, which
    names and costs its faults (QA B1: a calc made as a calc wrote `calc:<id>` faults that showed by that
    id with no cost). A rule moved to a calc is read from the calc: its current definition is what judged."""
    import json

    from baler.single import alarms, calc_periods

    out = {r["id"]: r for r in alarms.rules(app)}
    with app.pool.connection() as conn:
        rows = conn.execute("SELECT c.id, v.definition FROM calcs c JOIN calc_versions v ON v.calc_id = c.id "
                            "AND v.version = c.version WHERE c.shape = 'periods'").fetchall()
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
        rows.append({**r, "intervals": [[ranges.iso(a, z), ranges.iso(b, z)] for a, b in r["intervals"]],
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


def summarize(app, rows: list, start: float, end: float, rules: dict, sites: list | None = None,
              equips: list | None = None, spans: dict | None = None, pricer=None,
              waiting: dict | None = None, backfill_notes: bool = False) -> dict:
    """Fault rows from (rule_id, point uri, opened_at, cleared_at, backfilled) intervals, each clipped to
    its site's own range when `spans` ({site: (start, end)}) gives one, else to start..end. `backfill_notes`
    (fault history): a BACKFILL_NOTE_ONLY rule's equipment found only in a backfill is one data-quality note per
    rule, not a row (a replay's preview, where every row is backfilled, lists them all)."""
    from baler import haystack_api as ha
    from baler.bacnet_alarms import RULE_ID as CONTROLLER

    point_ids = list(dict.fromkeys(ha.uri_to_ref(r[1]) for r in rows))
    points = _records(app, point_ids)

    def ref(rec, tag):
        return getattr(rec.get(tag), "id", None) if rec else None
    owners = {pid: (ref(points.get(pid), "equipRef"), ref(points.get(pid), "siteRef")) for pid in point_ids}
    names = {k: str(r.get("dis") or k) for k, r in _records(
        app, list({x for e, s in owners.values() for x in (e, s) if x})).items()}

    groups: dict[tuple, dict] = {}
    for rule_id, uri, opened, cleared, backfilled, *period in rows:  # period: the alarm's id, when it is one
        pid = ha.uri_to_ref(uri)
        equip, site = owners.get(pid, (None, None))
        if (sites and site not in sites) or (equips and equip not in equips):
            continue
        s0, e0 = (spans or {}).get(site, (start, end))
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
    serving = hs.serving(app) if groups else set()
    withheld = undecided = 0
    gate: dict = {}  # rule_id: the not-judged reason it gives on such equipment, or None (the stored decision)
    dq: dict = {}  # rule_id: the flatlines found only in a rule's replay over stored history (one note each)
    for (rule_id, key), g in groups.items():
        rule = rules.get(rule_id) or {}
        if backfill_notes and rule.get("pack_rule") in BACKFILL_NOTE_ONLY and g["backfilled"] == g["occurrences"]:
            n = dq.setdefault(rule_id, {"rule_id": rule_id, "rule": rule.get("name") or rule_id, "points": set(),
                                        "equips": set(), "sites": set()})
            n["points"] |= g["points"]
            n["equips"].add(g["equip"] or key)
            n["sites"].add(g["site"])
            continue
        safety = g["equip"] in serving  # equipment serving a clinical, lab or collection space
        if safety and rule_id not in gate:
            gate[rule_id] = hs.withheld(app, rule)  # read only: no candidate code runs here (round 7 review, H-D)
        if safety and gate[rule_id] is not None:  # a pack rule, a copy of its code, a starter template, or undecided
            withheld += 1  # no energy-saving advice there, even from stored history (health_safety)
            undecided += gate[rule_id] != hs.REASON  # not judged: its health and safety check is undecided
            continue
        intervals = _merge(g["spans"])
        assert all(b > a for a, b in intervals), f"a fault interval of negative or no length: {intervals}"
        hours = sum(b - a for a, b in intervals) / 3600
        cph = exact = rule.get("cost_per_hour")
        if safety:  # a health and safety finding: no cost, no savings, no "not costed"
            cph = exact = price = None
        elif cph is not None:  # a figure a person set on the rule
            price = {"cost_per_hour": cph, "basis": "set on the rule",
                     "currency": pricer.tariff(g["site"]).get("currency") or None}
        else:
            price = pricer.per_hour(rule.get("pack_rule"), g["equip"], g["site"], intervals)
            cph = price["cost_per_hour"] if price else None
            exact = price.get("exact_per_hour", cph) if price else None
        point_dis = str((points.get(key) or {}).get("dis") or key)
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
                    "hours": round(hours, 3), "cost": _money(hours * exact) if exact is not None else None,
                    "cost_below_cent": exact is not None and 0 < abs(hours * exact) < 0.005,
                    "cost_per_hour": cph, "cost_basis": price["basis"] if price else None,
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
                    "_iv": intervals, "_streams": (price or {}).get("streams") if rule.get("cost_per_hour") is None
                    and not safety else None})
    _count_streams_once(out)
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
                       "faults_not_costed": sum(r["cost"] is None and priced(r) for r in out),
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
                       "hours_not_costed": round(sum(r["hours"] for r in out if r["cost"] is None and priced(r)), 3)}}


def _count_streams_once(rows: list[dict]) -> None:
    """Faults on the same equipment at the same time that cost the same energy stream (its cooling, its fan)
    count that stream once (rule-engine audit): a discharge temperature off setpoint, a missed economizer and a
    saturated coil on one AHU each priced a share of its cooling, and added up to more than all of it. At each
    moment each stream is charged to the costliest of the faults then open that cost it; the others' cost
    leaves that time out and says under which fault it is counted (cost_shared_with). A cost a person set on a
    rule is theirs and is not shared. Rows are changed in place; the working fields are removed."""
    by: dict = {}
    for r in rows:
        if r.get("_streams") and r["equip"] and r["cost"] is not None:
            by.setdefault(r["equip"], []).append(r)
    for rs in by.values():
        if len(rs) < 2:
            continue
        cuts = sorted({x for r in rs for a, b in r["_iv"] for x in (a, b)})
        charged = {id(r): 0.0 for r in rs}
        shared: dict = {id(r): set() for r in rs}
        shared_s = {id(r): 0.0 for r in rs}
        for a, b in itertools.pairwise(cuts):
            mid = (a + b) / 2
            live = [r for r in rs if any(x <= mid < y for x, y in r["_iv"])]
            elsewhere = set()
            for stream in {st for r in live for st in r["_streams"]}:
                have = [r for r in live if stream in r["_streams"]]
                top = max(have, key=lambda r: (r["_streams"][stream], r["rule_id"]))
                charged[id(top)] += top["_streams"][stream] * (b - a) / 3600
                for r in have:
                    if r is not top:
                        shared[id(r)].add(top["rule"])
                        elsewhere.add(id(r))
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
    for r in rows:
        r.pop("_iv", None)
        r.pop("_streams", None)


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

            findings.mark_held(app, got.get("rows") or [])
            from baler.single import fault_validity

            # the stored flag: a fault judged on stale (or undecided) inputs is said so, not a building fault
            fault_validity.mark_rows(app, got.get("rows") or [], got["start_ts"], got["end_ts"])
            send_json(h, 200, got)
        except hisquery.HisQueryError as exc:
            send_json(h, 400, {"error": str(exc)})
