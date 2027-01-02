"""
One printed page for people who don't run the building (#562): what the energy cost, each building against the same
dates a year before, what was fixed, and what it is thought to save. No point, rule or equipment names; the pages the
figures come from are linked.

    GET /reports/committee?range=&sites=    any role; an account limited to some sites gets a page about those

A period that runs to now stops at yesterday, so no part-day is set against a whole one. The change against the year
before is of the average whole day, and is given only where both years have readings for most days.
"""

from __future__ import annotations

import html
from datetime import date

from baler.single import access, ranges

ENOUGH = 0.9  # of the period's days whole in both years, or the change isn't given
CLASS_WORDS = {"safety": "safety", "comfort": "comfort", "energy": "energy waste", "equipment": "equipment", "data": "sensors and data"}
CSS = ("@page{size:letter;margin:10mm}body{font:13px system-ui,sans-serif;color:#222;max-width:900px;margin:16px auto;padding:0 12px}"
       "h1{font-size:20px;margin:0}h2{font-size:14px;margin:12px 0 4px}p{margin:4px 0}.meta,.note{color:#555;font-size:11px}.warn{color:#9a5b00}"
       ".big{display:flex;gap:28px;margin:8px 0}.big b{display:block;font-size:20px}table{border-collapse:collapse;width:100%;font-size:11px}"
       "th,td{text-align:left;padding:1px 6px;border-bottom:1px solid #eee}th{color:#555}td.n,th.n{text-align:right}@media print{body{margin:0;padding:0}}")


def _year_before(d: date) -> date:
    return d.replace(year=d.year - 1, day=28 if (d.month, d.day) == (2, 29) else d.day)


def _money(by: dict) -> str:
    return " and ".join(f"{v:,.0f} {c}".strip() for c, v in sorted(by.items()))


def _add(by: dict, cur: str | None, v) -> None:
    if v is not None:
        by[cur or "(no currency set)"] = by.get(cur or "(no currency set)", 0) + v


def data(app, rng: str, sites: list | None) -> dict:
    from baler.single import compare, energy, measured, units
    from baler.single import findings as fx

    span = ranges.resolve_sites(app, rng, sites)
    per = span.get("sites") or {}
    first = min((p["first"] for p in per.values()), default=span.get("first"))
    last = max((p["last"] for p in per.values()), default=span.get("last"))
    a, b = date.fromisoformat(first), date.fromisoformat(last)
    if span.get("partial") or any(p["partial"] for p in per.values()):  # to now: through the last day over everywhere
        b = min(b, date.fromisoformat(min(ranges.resolve(app, "yesterday", [s])["last"] for s in per)))
    if b < a:
        raise ValueError("this period has no whole day yet: choose a longer one")
    days = (b - a).days + 1
    e = energy.summary(app, f"{a}..{b}", sites)
    before = {r["site"]: r for r in energy.summary(app, f"{_year_before(a)}..{_year_before(b)}", sites)["sites"]}
    part = any(r.get("cost") is not None and r.get("cost_demand") is None for r in e["sites"])  # billed by whole months
    if energy.hide_rates(None):  # a page to hand round
        e = energy.redact(e)
    rows, unit = [], next((r["area_unit"] for r in e["sites"] if r.get("area_unit")), None)
    for r in e["sites"]:
        was = before.get(r["site"]) or {}
        fair = min(r.get("whole_days") or 0, was.get("whole_days") or 0) >= ENOUGH * days and not r.get("doubtful") and not was.get("doubtful")
        per_area = r.get("kwh_per_area")
        if per_area is not None and r.get("area_unit") != unit:
            try:
                per_area = per_area / units.factor(r.get("area_unit"), unit)[0]
            except units.UnitError:
                per_area = None
        rows.append({"site": r["site"], "dis": r["dis"], "kwh": r.get("kwh"), "per_area": per_area, "cost": r.get("cost"), "currency": r.get("currency"),
                     "doubtful": bool(r.get("doubtful")), "whole_days": r.get("whole_days") or 0,
                     "day": r.get("daily_mean") if fair else None, "day_before": was.get("daily_mean") if fair else None})
    rows.sort(key=lambda r: (r["per_area"] is None, -(r["per_area"] or 0), -(r["kwh"] or 0), r["dis"]))
    both = [r for r in rows if r["day"] is not None and r["day_before"]]
    cost, saved, could = {}, {}, {}
    for r in rows:
        _add(cost, r["currency"], r["cost"])
    cur = {access.to_uri(r["site"]): r["currency"] for r in rows}
    ids = {access.to_uri(s) for s in (sites or per)}
    fixed, still = {}, {}
    with app.pool.connection() as conn:
        found = conn.execute("SELECT site, class, state, fixed_at, CASE WHEN json_valid(measure) THEN json_extract(measure, '$.annual_cost') END, "
                             "kind, rule_id, subject FROM findings").fetchall()
    by_site: dict[str, list] = {}
    gate, withheld = fx.withheld_gate(app), 0
    for site, cls, state, at, annual, kind, rule_id, subject in found:
        if site not in ids:
            continue
        in_fixed = state in ("fixed", "verified") and at and \
            a.isoformat() <= (ranges.iso(at, fx.site_tz(app, site)) or "")[:10] <= b.isoformat()
        if not in_fixed and state not in fx.OPEN:  # in no count here, withheld or not
            continue
        if gate({"site": site, "kind": kind, "rule_id": rule_id, "subject": subject}):  # #408: as the findings list;
            withheld += 1  # "left out" counts only one a count here would otherwise hold
            continue
        n = by_site.setdefault(site, [0, 0])
        if in_fixed:
            fixed[cls] = fixed.get(cls, 0) + 1
            n[0] += 1
            _add(saved, cur.get(site), annual)
        elif state in fx.OPEN:
            still[cls] = still.get(cls, 0) + 1
            n[1] += 1
            _add(could, cur.get(site), annual)
    for r in rows:
        r["fixed"], r["open"] = by_site.get(access.to_uri(r["site"]), (0, 0))
    # the buildings with a budget for these dates, and readings for them (#549)
    spread, budget = compare.share(app, [r["site"] for r in rows], a, b), {"kwh": None, "cost": {}}
    fit = [(r, spread[r["site"]]) for r in rows if r["whole_days"] >= ENOUGH * days and not r["doubtful"]]
    kwh = [(r["kwh"], s["kwh"]) for r, s in fit if s["kwh"]]
    budget["kwh"] = (len(kwh), sum(x for x, _s in kwh), sum(s for _x, s in kwh)) if kwh else None
    for r, s in fit:
        if s["cost"] and r["cost"] is not None and r["currency"] == s["currency"] and not part:
            n, x, y = budget["cost"].get(s["currency"], (0, 0, 0))
            budget["cost"][s["currency"]] = (n + 1, x + r["cost"], y + s["cost"])
    return {"not_measured": measured.says(app, [r["site"] for r in rows]), "budget": budget, "first": a.isoformat(), "last": b.isoformat(), "days": days, "rows": rows, "area_unit": unit, "cost": cost,
            "kwh": sum(r["kwh"] or 0 for r in rows), "compared": len(both),
            "change_pct": 100 * (sum(r["day"] for r in both) / sum(r["day_before"] for r in both) - 1) if both else None,
            "fixed": fixed, "open": still, "withheld": withheld, "part_cost": part, "saved": saved, "could": could, "zones": sorted({p["tz"] for p in per.values()})}


def _change(day, before) -> str:
    if day is None or not before:
        return "not comparable"
    pct = 100 * (day / before - 1)
    return "about the same" if abs(pct) < 0.5 else f"{abs(pct):.0f} % {'more' if pct > 0 else 'less'}"


def _budget(b: dict, e) -> str:
    said = [(n, f"{x:,.0f} of {y:,.0f} {unit} ({100 * x / y:.0f} %)") for unit, (n, x, y) in
            [*([("kWh", b["kwh"])] if b["kwh"] else []), *sorted(b["cost"].items())]]
    if not said:
        return "No budget is recorded in Baler that covers these dates, so none is compared."
    return ("Against budget: " + "; ".join(f"{n} building{'s' if n != 1 else ''} used {e(t)}" for n, t in said) +
            ". A budget for these dates is the yearly one spread evenly over its days, so a season can read over or under it.")


def _count(by: dict) -> str:
    return ", ".join(f"{n} {CLASS_WORDS.get(c, c)}" for c, n in sorted(by.items(), key=lambda x: (x[0] != "safety", -x[1]))) or "none"


def render(d: dict) -> str:
    e = html.escape
    n, u = len(d["rows"]), d["area_unit"]
    tot = _change(100 + d["change_pct"], 100) if d["change_pct"] is not None else "not comparable"
    some = f" ({d['compared']} of {n} buildings)" if d["compared"] not in (0, n) else ""
    odd = [r["dis"] for r in d["rows"] if r["doubtful"]]
    short = [r["dis"] for r in d["rows"] if r["whole_days"] < ENOUGH * d["days"]]

    def yearly(by):
        return f"{e(_money(by))} a year" if by else "no figure entered"

    body = "".join(
        f"<tr><td>{e(r['dis'])}{' *' if r['doubtful'] or r['dis'] in short else ''}</td><td class=n>{'–' if r['kwh'] is None else format(r['kwh'], ',.0f')}</td>"
        f"<td class=n>{'–' if r['per_area'] is None else format(r['per_area'], ',.2f')}</td><td class=n>{'–' if r['cost'] is None else e(_money({r['currency'] or '': r['cost']}))}</td>"
        f"<td class=n>{_change(r['day'], r['day_before'])}</td><td class=n>{r['fixed']}</td><td class=n>{r['open']}</td></tr>" for r in d["rows"])
    return ("<!DOCTYPE html><html lang=en><head><meta charset=utf-8>"
            f"<title>Buildings summary, {d['first']} to {d['last']}</title><style>{CSS}</style></head><body><h1>Buildings summary</h1>"
            f"<p class=meta>{n} building{'s' if n != 1 else ''} · {d['first']} to {d['last']}, each building's own days ({e(', '.join(d['zones']))})</p>"
            f"<div class=big><div><b>{e(_money(d['cost'])) or 'no tariff set'}</b>energy cost</div><div><b>{d['kwh']:,.0f} kWh</b>energy used</div>"
            f"<div><b>{tot}</b>energy a day, against the year before{some}</div></div>"
            "<h2>Buildings, most energy for their size first</h2><table><thead><tr><th>Building</th><th class=n>Energy (kWh)</th>"
            f"<th class=n>kWh per {e(u or 'area')}</th><th class=n>Cost</th><th class=n>Against the year before</th><th class=n>Problems fixed</th><th class=n>Still open</th></tr></thead><tbody>{body}</tbody></table>"
            + (f"<p class=note>* Doubtful meter readings, or readings for only part of the period: {e(', '.join(dict.fromkeys(odd + short)))}. A total with these in it is a low or uncertain one.</p>" if odd or short else "")
            + "<h2>Problems</h2>"
            f"<p>Fixed in the period: {_count(d['fixed'])}. Still open: {_count(d['open'])}. <a href=\"/ui/#findings\">See each one</a>.</p>"
            + (f"<p class=note>Left out: {d['withheld']} problem{'s' if d['withheld'] != 1 else ''} raised before its unit was marked as serving "
               "clinical rooms. Its rule gives such a unit no advice and no cost, so it is in no count or saving here.</p>" if d.get("withheld") else "")
            + "<h2>Savings</h2>"
            f"<p><b>Estimated</b>, not measured: {yearly(d['saved'])} from what was fixed; {yearly(d['could'])} still to be had from what is open. "
            "These are the yearly figures people entered on each problem. <b>Measured</b>: none on this page. <a href=\"/ui/#energy\">Compare a building with its own baseline</a> to measure one.</p>"
            f"<p class=note>{e(' '.join(d['not_measured']))}</p>"
            f"<p class=note>The change is of the average whole day, given only where both years have readings for at least {ENOUGH:.0%} of days; it isn't adjusted for weather. "
            f"Costs use the tariffs entered in Baler{', and leave out demand and fixed charges where the period is not whole calendar months' if d['part_cost'] else ''}. {_budget(d['budget'], e)}</p></body></html>")


def register(app) -> None:
    from baler.single.app import require, send_json

    @app.route("GET", "/reports/committee")
    def get_page(h, app, path, query, body):
        from baler.single.dashboards import send_page

        claims = require(h, app)
        if not claims:
            return
        asked = [s.strip().lstrip("@") for s in (query.get("sites") or [""])[0].split(",") if s.strip()]
        try:
            sites = access.narrow_sites(access.scope(app, claims), asked or None)
            known = {s["id"] for s in access.all_sites(app)}
            for s in asked:  # #628: an unknown site is refused, never a page about no buildings
                if s not in known:
                    raise access.NotFound(f"no such site: {s}")
        except access.NotFound as exc:
            send_json(h, 404, {"error": str(exc)})
            return
        send_page(h, render(data(app, (query.get("range") or ["pastYear"])[0].replace(",", ".."), sites)))
