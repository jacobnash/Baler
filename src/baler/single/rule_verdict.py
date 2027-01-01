"""
What a run of a rule judged, by unit (#471, #502, #503): the one answer every rule test and run gives back.

A rule's test over the last 30 days (Alarms), its test now, "Run now", "Backfill 30 days" and a rule-shaped
calculation's test (Calculations) each hand their run's result to verdict(), and the page shows what it says. So
a unit the rule could not judge is never read as a pass, and the same rule on the same units gives the same
answer on either page.

    verdict(app, rule, res, start, end, faults=None) -> {
        "units": n,                 every unit the rule is about (its kinds' equipment, and the equipment of its points)
        "judged": [{equip, dis, site_dis, fault, hours, part}],     judged for some of the period
        "not_judged": [{equip, dis, site_dis, code, why}],          not judged at all, and why
        "not_applicable": [{equip, dis, site_dis, why}],            an optional component it has no point for
        "in_fault": k, "hours": h,   over the judged units only (None when nothing was judged)
        "says": ["Judged 2 of 4 units ...", "Not judged: ..."]       the lines the page shows, in order
    }

The reasons are live judging's own words, from the same sources: a point the rule looks at, or reads beside it
with sib(), missing on the unit is rule_packs.can_run's "insufficient points (...)" (what Today, Alarms, Tagging and
fault history say: unit_health.checks_of); a point it has but could not judge is the rule's own word on it (the
frame's not-judged reason, "no readings", an input gone quiet), as rule_judgement keeps it for live judging.
"""

from __future__ import annotations

import logging
import re

log = logging.getLogger(__name__)
NO_READINGS = "no readings"  # the frame's own word for a point with nothing stored (alarms._FRAME)


def _ref(p: str) -> str:
    return str(p).lstrip("@")


def _plural(n: int, word: str) -> str:
    return f"{n} {word}{'' if n == 1 else 's'}"


def _nj_map(res: dict) -> dict:
    """{point ref: {reason, share, now}}: what a run could not judge, per point (a replay's not_judged_points, or
    a live run's not_judged dict)."""
    src = res.get("not_judged_points")
    if not isinstance(src, dict):
        src = res.get("not_judged") if isinstance(res.get("not_judged"), dict) else {}
    return {_ref(k): v for k, v in (src or {}).items() if isinstance(v, dict)}


def _faulted(res: dict) -> set[str]:
    """The point refs a run found in fault: a replay's intervals, a live run's matches."""
    out = {_ref(x[0]) for x in res.get("intervals") or [] if x}
    m = res.get("matches")
    if isinstance(m, dict):
        out |= {_ref(k) for k, v in m.items() if v}
    elif isinstance(m, list):
        out |= {_ref(x.get("point_ref")) for x in m if isinstance(x, dict) and x.get("point_ref")}
    return out


def _no_readings(app, uris: list[str], start: float, end: float) -> set[str]:
    """Of `uris`, those with no stored reading that reaches [start, end): none at all, or all after its end."""
    if not uris:
        return set()
    have = set()
    with app.pool.connection() as conn:
        for i in range(0, len(uris), 500):
            part = uris[i:i + 500]
            have |= {u for (u,) in conn.execute(
                f"SELECT uri FROM points WHERE uri IN ({','.join('?' * len(part))}) AND last_ts IS NOT NULL AND "
                "first_ts < ?", (*part, end * 1000))}
    return set(uris) - have


def verdict(app, rule: dict, res: dict, start: float, end: float, faults: dict | None = None) -> dict:
    """What `res` (alarms.replay's, alarms.evaluate's, or calc_periods' answer for `rule`) judged, by unit. `faults`:
    faults.summarize's answer over the same rows, for the hours (a live run has none)."""
    import openhay as oh

    from baler import haystack_api as ha
    from baler.single import findings as fx
    from baler.single import rule_packs, unit_health

    flt, code = rule.get("filter") or "", rule.get("code")
    ids = [_ref(p) for p in res.get("ids") or []]
    pm = fx._point_map(app)
    uri_of = {p: ha.ref_to_uri(p) for p in ids}
    # the units: the equipment of the kinds the rule names (its filter's equipRef->ahu: a unit of that kind with
    # no point it looks at is one it can't judge, not one it passed), and the equipment of each of its points
    units: dict[str, list[str]] = {}
    for p in ids:
        e = (pm.get(uri_of[p]) or (None, None))[0] or uri_of[p]  # a point of no equipment is its own unit
        units.setdefault(e, []).append(p)
    # (a filter held to some records, siteRef==@s2, is about those alone: its kind's other units are not its own)
    for k in () if re.search(r"(siteRef|equipRef|id)\s*==", flt) else rule_packs.kinds(rule.get("pack_rule"), flt):
        try:
            for r in app.backend.read_filter(f"equip and {k}", None):
                units.setdefault(ha.ref_to_uri(r["id"].id), [])
        except Exception:  # a kind no filter can read adds no unit; its points still do
            log.warning("rule_verdict: equipment of kind %r not readable", k, exc_info=True)
    by_equip: dict[str, list[str]] = {}
    for u, (e, _s) in pm.items():
        if e in units:
            by_equip.setdefault(e, []).append(u)
    markers = unit_health._his_markers(app)
    recs = {}
    want = [ha.uri_to_ref(u) for u in units]
    sites = set()
    for r in (app.backend.read_ids([oh.Ref(x) for x in want]) if want else []):
        if r:
            recs[ha.ref_to_uri(r["id"].id)] = r
            if r.get("siteRef") is not None:
                sites.add(r["siteRef"].id)
    site_dis = {ha.ref_to_uri(r["id"].id): r.get("dis") or r["id"].id
                for r in (app.backend.read_ids([oh.Ref(s) for s in sorted(sites)]) if sites else []) if r}
    nj = _nj_map(res)
    failed = {_ref(p) for ids_, _e in (res.get("failed") or []) if isinstance(ids_, list) for p in ids_} \
        if isinstance(res.get("failed"), list) else {ha.uri_to_ref(u) for u in (res.get("failed") or {})}
    quiet = _no_readings(app, list(uri_of.values()), start - int(rule.get("lookback_min") or 60) * 60, end)
    fault_pts = _faulted(res)
    judged, not_judged, not_applicable = [], [], []
    for e, pts in units.items():
        rec = recs.get(e) or {}
        site = rec.get("siteRef")
        item = {"equip": e, "dis": rec.get("dis") or (pts and pts[0]) or e,
                "site_dis": site_dis.get(ha.ref_to_uri(site.id)) if site is not None else None}
        got = rule_packs.can_run(flt, code, [markers.get(p, ()) for p in by_equip.get(e, [])], bool(pts))
        if not got["runs"] and not got["missing"]:
            not_applicable.append({**item, "why": got["why"]})
            continue
        if got["missing"]:  # live judging's words for it (unit_health.checks_of: points_missing)
            not_judged.append({**item, "code": "points_missing", "why": got["why"]})
            continue
        whys, part = [], []
        for p in pts:
            x = nj.get(p) or {}
            if p in failed:
                whys.append(x.get("reason") or "could not be judged")
            elif uri_of[p] in quiet:
                whys.append(NO_READINGS)
            elif x and (x.get("share") is None or float(x.get("share") or 0) >= 1):
                whys.append(x.get("reason") or "an input unknown")
            else:
                if x.get("reason"):
                    part.append(f"{x['reason']} ({round(100 * float(x.get('share') or 0))}% of the time)")
                whys.append(None)
        if whys and all(w is not None for w in whys):
            not_judged.append({**item, "code": "rule_could_not_judge", "why": "; ".join(dict.fromkeys(whys))})
            continue
        judged.append({**item, "fault": any(p in fault_pts for p in pts), "hours": None,
                       "part": "; ".join(dict.fromkeys(part)) or None})
    for xs in (judged, not_judged, not_applicable):
        xs.sort(key=lambda x: (str(x.get("site_dis") or ""), str(x["dis"])))
    v = {"units": len(units), "judged": judged, "not_judged": not_judged, "not_applicable": not_applicable,
         "kinds": list(rule_packs.kinds(rule.get("pack_rule"), flt))}
    return with_hours(v, faults)


def with_hours(v: dict, faults: dict | None) -> dict:
    """`v` with each judged unit's hours in fault from faults.summarize's rows (over judged units only:
    judged_rows), its totals and its lines in words. Without `faults` (a run now): no hours."""
    hours: dict = {}
    for row in (faults or {}).get("rows") or []:
        hours[row.get("equip")] = hours.get(row.get("equip"), 0.0) + float(row.get("hours") or 0)
    judged, units = v["judged"], v["units"]
    for x in judged:
        x["hours"] = round(hours.get(x["equip"], 0.0), 2) if faults is not None else None
        x["fault"] = x["fault"] or bool(hours.get(x["equip"]))
    n = len(judged)
    k = sum(1 for x in judged if x["fault"])
    h = round(sum(x["hours"] or 0 for x in judged), 2) if n and faults is not None else None
    says = []
    if not units:
        kinds = v.get("kinds") or []
        says.append("Judged no unit: no point matches the rule's filter, and " + (
            f"there is no equipment of the kind it names ({', '.join(kinds)})" if kinds else
            "it names no kind of equipment (equipRef->ahu, say) whose units could be listed"))
    elif not n:
        says.append(f"Judged no unit: none of the {_plural(units, 'unit')} it is about could be judged")
    else:
        says.append(f"Judged {n} of {_plural(units, 'unit')}: in fault {k} of {n} judged"
                    + (f", {h:g} h in fault over the {n} judged" if h is not None else ""))
    by: dict[str, list[str]] = {}
    for x in v["not_judged"]:
        by.setdefault(x["why"], []).append(x["dis"])
    for why, names in by.items():
        says.append(f"Not judged ({len(names)}): {', '.join(names)}: {why}")
    for x in v["not_applicable"]:
        says.append(f"Not applicable: {x['dis']}: {x['why']}")
    return {**v, "in_fault": k if n else None, "hours": h, "says": says}


def judged_rows(app, v: dict, rows: list) -> list:
    """Of fault rows [(rule, point uri, a, b, backfilled)], those on a judged unit: a period on a unit the rule could
    not judge is no answer about it."""
    from baler.single import findings as fx

    pm = fx._point_map(app)
    ok = {x["equip"] for x in v["judged"]}
    return [r for r in rows if ((pm.get(r[1]) or (None, None))[0] or r[1]) in ok]


def previous_version(app, alarm_rows: list, rows: list) -> list:
    """Fault history's rows (faults.history), each one a rule found before its verdict last changed (fault_dates.
    changed_at: its code, filter, form or lookback edited, or switched on) and not judged again since marked so
    (#502), in #472's words: "from the previous version: rule changed <time>; not re-checked since".

    A period is the previous version's when it began before the change and is either a live one that ended before
    it (the rules loop judged it then), or a backfilled one with no backfill up to the present since the change
    that began judging at or before it (replay_runs; #622: a short backfill leaves the days before it marked). A live one still on after the change is judged by the new version from then: not marked. A rule
    moved to a calc is not marked: its edit is a new version computed over history before it is accepted
    (calc_versions). Nothing stored is changed: a mark, and Backfill (the row's Recalculate) re-judges it."""
    from baler import haystack_api as ha
    from baler.single import fault_dates
    from baler.single import findings as fx

    rids = sorted({r[0] for r in alarm_rows})
    if not rids:
        return rows
    with app.pool.connection() as conn:
        moved = {r for r, c in conn.execute(f"SELECT id, calc_id FROM rules WHERE id IN ({','.join('?' * len(rids))})",
                                            rids).fetchall() if c is not None}
        changed = {}
        for r in rids:
            ch = None if r in moved else fault_dates.changed_at(conn, r)
            if ch and ch[0]:
                changed[r] = ch[0]
        runs: dict[str, list] = {}  # each rule's replays up to the present: (where it began judging, done)
        for rid, start, done in conn.execute(f"SELECT rule_id, start, done FROM replay_runs WHERE rule_id IN "
                                             f"({','.join('?' * len(rids))})", rids):
            runs.setdefault(rid, []).append((start, done))
    def judged_again(rid, a, ch):  # a backfill up to the present since the change that judged from `a` or before
        return any(d > ch and (s is None or s <= a) for s, d in runs.get(rid, ()))
    prev: dict[str, set] = {}
    for rid, uri, a, b, bf, *_ in alarm_rows:
        ch = changed.get(rid)
        if ch is None or a >= ch:
            continue
        if (bf and judged_again(rid, a, ch)) or (not bf and (b is None or b > ch)):
            continue
        prev.setdefault(rid, set()).update((uri, ha.uri_to_ref(uri)))
    for r in rows:
        mine = prev.get(r.get("rule_id"))
        if mine and mine & set(r.get("point_ids") or []):
            when = fx.local(changed[r["rule_id"]], fx.site_tz(app, r.get("site")))
            r["previous_version"] = {"at": changed[r["rule_id"]], "changed": when,
                                     "says": f"from the previous version: rule changed {when}; not re-checked since",
                                     "recalculate": "Backfill 30 days on the rule judges it again with the rule as "
                                                    "it is now"}
    return rows
