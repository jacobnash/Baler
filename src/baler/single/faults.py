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

    GET /faults?range=pastWeek&sites=a,b&equips=..     anyone logged in
"""

from __future__ import annotations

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


def history(app, rng: str = "pastWeek", sites: list | None = None, equips: list | None = None) -> dict:
    resolved = ranges.resolve_sites(app, rng, sites)
    start, end = resolved["start"], resolved["end"]
    spans = {sid: (x["start"], x["end"]) for sid, x in resolved["sites"].items()}
    with app.pool.connection() as conn:
        # a connector down is no equipment fault (connector_alarms): the alarm list has it, fault history not
        rows = conn.execute("SELECT rule_id, point_uri, opened_at, cleared_at, backfilled, id FROM alarms "
                            "WHERE opened_at < ? AND (cleared_at IS NULL OR cleared_at > ?) AND rule_id NOT LIKE "
                            "'connector:%'", (end, start)).fetchall()
    out = summarize(app, rows, start, end, rules_and_calcs(app), sites, equips, spans, waiting=rejudging(app))
    return out | {"range": rng, "resolved": resolved}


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
              waiting: dict | None = None) -> dict:
    """Fault rows from (rule_id, point uri, opened_at, cleared_at, backfilled) intervals, each clipped to
    its site's own range when `spans` ({site: (start, end)}) gives one, else to start..end."""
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

    pricer = pricer or fault_cost.Pricer(app)
    out = []
    for (rule_id, key), g in groups.items():
        rule = rules.get(rule_id) or {}
        intervals = _merge(g["spans"])
        assert all(b > a for a, b in intervals), f"a fault interval of negative or no length: {intervals}"
        hours = sum(b - a for a, b in intervals) / 3600
        cph = exact = rule.get("cost_per_hour")
        if cph is not None:  # a figure a person set on the rule
            price = {"cost_per_hour": cph, "basis": "set on the rule",
                     "currency": pricer.tariff(g["site"]).get("currency") or "USD"}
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
                    "hours": round(hours, 3), "cost": round(hours * exact, 2) if exact is not None else None,
                    "cost_per_hour": cph, "cost_basis": price["basis"] if price else None,
                    # QA B8: null is "not costed", with why; it is never shown or added as 0
                    "not_costed": None if cph is not None else (price or {}).get("not_costed") or
                    "no cost model for this rule: set a cost per hour on the rule to cost it",
                    # no cost model (a controller's alarm, a rule a person wrote) still has its site's
                    # currency, so a cost set on it later and the row's totals agree (portfolio audit 1)
                    "currency": price["currency"] if price else ((pricer.tariff(g["site"]).get("currency") or "USD")
                                                                 if g["site"] else None),
                    "intervals": [[round(a), round(b)] for a, b in intervals]})
    out.sort(key=lambda r: (-(r["cost"] or 0), -r["hours"], r["rule"], str(r["equip_dis"])))

    def money(rows) -> dict:
        """cost and currency over rows; in several currencies, each totalled on its own and never added
        (QA B11): cost None, cost_by_currency {currency: total}."""
        by: dict = {}
        for r in rows:
            if r["cost"] is not None:
                by[r.get("currency") or "?"] = round(by.get(r.get("currency") or "?", 0.0) + r["cost"], 2)
        if len(by) > 1:
            return {"cost": None, "currency": "mixed", "cost_by_currency": dict(sorted(by.items()))}
        return {"cost": next(iter(by.values()), None), "currency": next(iter(by), None), "cost_by_currency": None}

    def roll(key, label):
        acc: dict = {}
        for r in out:
            a = acc.setdefault(r[key], {key: r[key], label: r[label], "faults": 0, "hours": 0.0,
                                        "hours_not_costed": 0.0, "_rows": []})
            a["faults"] += 1
            a["hours"] = round(a["hours"] + r["hours"], 3)
            a["_rows"].append(r)
            if r["cost"] is None:
                a["hours_not_costed"] = round(a["hours_not_costed"] + r["hours"], 3)
        rolled = [{**{k: v for k, v in a.items() if k != "_rows"}, **money(a["_rows"])} for a in acc.values()]
        return sorted(rolled, key=lambda a: (-(a["cost"] or 0), -a["hours"]))
    tm = money(out)
    return {"start": start, "end": end, "rows": out,
            "by_site": roll("site", "site_dis"), "by_rule": roll("rule_id", "rule"),
            "totals": {"faults": len(out), "hours": round(sum(r["hours"] for r in out), 3),
                       "currency": tm["currency"], "cost": tm["cost"], "cost_by_currency": tm["cost_by_currency"],
                       # what the cost total leaves out: faults with no cost basis, by count and hours
                       "faults_not_costed": sum(r["cost"] is None for r in out),
                       "hours_not_costed": round(sum(r["hours"] for r in out if r["cost"] is None), 3)}}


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
            got = public(history(app, rng, sites, equips))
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
