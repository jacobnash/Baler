"""
Every chosen site against its own baseline at once, ranked, with a yearly budget beside it (#549).

    GET  /energy/compare?baseline=&range=&sites=     each site's use against what its baseline expects, the most over it
                         first. Any role, for the sites they reach
    GET  /energy/budget?year=&sites=                 each site's yearly budget and its use so far in that year. Any role
    POST /energy/budget {site, year, kwh, cost}      set a site's budget for a calendar year; both null removes it (admin)

A site's result is the one the baseline comparison gives for it alone (energy.baseline: the same model, checks and
limits), only the meter readings are read for many sites together. Only a result that tool shows is ranked, by its
percentage; one it doesn't show, or one from doubtful meter readings, is listed after them with why, and no figure.

A budget is an amount of kWh, of money, or both, for a calendar year on the site's clock. Money is in the currency of
the site's tariff when it was entered.
"""

from __future__ import annotations

import json
import math
import time
from datetime import date

from baler.single import access, energy, mv, ranges

TOGETHER = 25  # sites read in one run of the energy program


def compare(app, sites: list[str], baseline: str, rng: str) -> list[dict]:
    groups: dict[tuple, list] = {}  # sites whose dates are the same instants are read together
    for s in sites:
        b, r = ranges.resolve(app, baseline, [s]), ranges.resolve(app, rng, [s])
        if not (b["start"] < b["end"] and r["start"] < r["end"]):
            raise ValueError("each period needs its start before its end")
        groups.setdefault((b["start"], b["end"], r["start"], r["end"], r["first"], r["last"]), []).append(s)
    names = {r["id"].id: str(r.get("dis") or r["id"].id) for r in app.backend.read_filter("site", None)}
    out = []
    pad = mv.RUN_CONTEXT * 86400
    for (bs, be, rs, re_, first, last), members in groups.items():
        for i in range(0, len(members), TOGETHER):
            some = members[i:i + TOGETHER]
            read = [{x["site"]: x for x in energy.summary(app, sites=some, start=a, end=z)["sites"]}
                    for a, z in ((bs, be), (rs, re_), (rs - pad, min(re_ + pad, time.time())))]
            for s in some:
                row = {"site": s, "dis": names.get(s, s), "first": first, "last": last, "ranked": False}
                out.append(row)
                if not (read[1].get(s) or {}).get("daily"):
                    row["why"] = "Not compared: no meter data in this period."
                    continue
                try:
                    got = energy.baseline(app, s, bs, be, rs, re_, rows=[[x[s]] if s in x else [] for x in read])
                except ValueError as exc:
                    row["why"] = f"Not compared: {exc}."
                    continue
                rep = got["report"]
                row["ranked"] = bool(rep["finding"] and not got["cautions"] and rep["savings_pct"] is not None)
                row["why"] = " ".join(got["cautions"]) if rep["finding"] and got["cautions"] else rep["verdict"]
                row["overlap"] = rep["overlap"]
                if row["ranked"]:  # over the baseline is a plus here, a saving a minus
                    row |= {"difference_kwh": -rep["savings_kwh"], "difference_pct": -rep["savings_pct"], "expected_kwh": rep["expected_kwh"],
                            "actual_kwh": rep["actual_kwh"], "uncertainty_kwh": rep["uncertainty_kwh"], "money": got["money"]}
    out.sort(key=lambda r: (not r["ranked"], -r.get("difference_pct", 0), r["dis"]))
    for n, r in enumerate((r for r in out if r["ranked"]), 1):
        r["rank"] = n
    return out


# ------------------------------------------------------------------ budgets

def budgets(app, sites: list[str] | None = None) -> dict[tuple[str, int], dict]:
    """{(site, year): {"kwh", "cost", "currency"}}."""
    with app.pool.connection() as conn:
        rows = conn.execute("SELECT site_ref, year, kwh, cost, currency FROM site_budgets WHERE (? IS NULL OR site_ref IN "
                            "(SELECT value FROM json_each(?))) ORDER BY site_ref, year", (None if sites is None else 1, json.dumps(sites or []))).fetchall()
    return {(s, y): {"kwh": k, "cost": c, "currency": cur} for s, y, k, c, cur in rows}


def set_budget(app, req: dict, who: str | None, sc=None) -> tuple[dict | None, dict | None]:
    """(what it was, what it is now)."""
    site, year = req.get("site"), req.get("year")
    if not isinstance(site, str) or site not in energy._site_ids(app) or (access.limited(sc) and not sc.allows_site(site)):
        raise ValueError("no such site")
    if isinstance(year, bool) or not isinstance(year, int) or not 2000 <= year <= 2100:
        raise ValueError("year is a calendar year, e.g. 2026")
    new = {}
    for k in ("kwh", "cost"):
        v = req.get(k)
        if v is not None and (isinstance(v, bool) or not isinstance(v, (int, float)) or not math.isfinite(v) or v <= 0):
            raise ValueError(f"{k} is a number over 0, or null for none")
        new[k] = v
    tariff = energy.tariff_for_sites(app, [site])[site]
    if new["cost"] is not None and not tariff:
        raise ValueError("set the site's tariff first: a budget in money is in its currency")
    new["currency"] = (tariff.get("currency") or "USD") if new["cost"] is not None else None
    was = budgets(app, [site]).get((site, year))
    gone = new["kwh"] is None and new["cost"] is None
    with app.pool.connection() as conn, conn.transaction():
        conn.execute("DELETE FROM site_budgets WHERE site_ref = ? AND year = ?", (site, year))
        if not gone:
            conn.execute("INSERT INTO site_budgets (site_ref, year, kwh, cost, currency, set_by, set_at) VALUES (?,?,?,?,?,?,?)",
                         (site, year, new["kwh"], new["cost"], new["currency"], who, time.time()))
    return was, None if gone else new


def against(app, year: int, sites: list[str]) -> list[dict]:
    """Each site's budget for `year`, and its use from 1 January to now or the year's end."""
    have = budgets(app, sites)
    asked = [s for s in sites if (s, year) in have]
    if not asked:
        return []
    e = energy.summary(app, f"{year}-01-01..{year}-12-31", asked)
    out = []
    for r in e["sites"]:
        b, span = have[(r["site"], year)], e["resolved"]["sites"][r["site"]]
        days = (span["end"] - span["start"]) / 86400
        row = {"site": r["site"], "dis": r["dis"], "year": year, "budget_kwh": b["kwh"], "budget_cost": b["cost"], "currency": b["currency"],
               "used_kwh": r.get("kwh"), "used_cost": None, "year_pct": round(100 * days / (date(year + 1, 1, 1) - date(year, 1, 1)).days, 1), "notes": []}
        if (r.get("whole_days") or 0) < 0.9 * int(days):
            row["notes"].append(f"readings for {r.get('whole_days') or 0} whole days of {int(days)} so far, so its use reads low")
        if r.get("doubtful"):
            row["notes"].append(f"doubtful meter readings: {r['doubtful_reason']}")
        if b["cost"] is not None and r.get("cost") is not None:
            if r["currency"] != b["currency"]:
                row["notes"].append(f"the budget is in {b['currency']} and the tariff now in {r['currency']}: costs not compared")
            else:
                row["used_cost"] = r["cost"]
                if r.get("cost_note"):
                    row["notes"].append("its cost leaves out the demand and fixed charges of any month that isn't whole")
        for k in ("kwh", "cost"):
            row[f"{k}_pct"] = round(100 * row[f"used_{k}"] / b[k], 1) if b[k] and row[f"used_{k}"] is not None else None
        out.append(row)
    return out


def share(app, sites: list[str], a: date, b: date) -> dict[str, dict]:
    """{site: {"kwh", "cost", "currency"}}: each yearly budget spread evenly over its days, for the days from a to b; only
    a site with a budget for every year they touch."""
    have, out = budgets(app, sites), {}
    for s in sites:
        parts = []
        for y in range(a.year, b.year + 1):
            days = (min(b, date(y, 12, 31)) - max(a, date(y, 1, 1))).days + 1
            parts.append((have.get((s, y)) or {}, days / (date(y + 1, 1, 1) - date(y, 1, 1)).days))
        cur = {p.get("currency") for p, _d in parts}
        out[s] = {k: sum(p[k] * d for p, d in parts) if all(p.get(k) for p, _d in parts) and (k == "kwh" or len(cur) == 1) else None
                  for k in ("kwh", "cost")} | {"currency": next(iter(cur))}
    return out


def chosen(app, claims, query):
    """The caller's sites among ?sites=, or every one of theirs. access.NotFound for one they can't reach."""
    got = access.narrow_sites(access.scope(app, claims), [x for x in (query.get("sites") or [""])[0].split(",") if x] or None)
    every = energy._site_ids(app)
    return every if got is None else [s for s in every if s in set(got)]


def register(app) -> None:
    from baler.single.app import client_ip, json_body, require, send_json
    from baler.single.edit import _who as who_is

    @app.route("GET", "/energy/compare")
    def get_compare(h, app, path, query, body):
        claims = require(h, app)
        if not claims:
            return
        try:
            sites = chosen(app, claims, query)
        except access.NotFound as exc:
            send_json(h, 404, {"error": str(exc)})
            return
        if not (query.get("baseline") or [""])[0].strip():
            raise ValueError("baseline is required, e.g. baseline=2026-01-01..2026-06-30")
        send_json(h, 200, {"sites": compare(app, sites, query["baseline"][0], (query.get("range") or ["pastMonth"])[0]),
                           "units": {"difference_kwh": "kWh over (+) or under (-) what the site's baseline expects"}})

    @app.route("GET", "/energy/budget")
    def get_budget(h, app, path, query, body):
        claims = require(h, app)
        if not claims:
            return
        try:
            sites = chosen(app, claims, query)
        except access.NotFound as exc:
            send_json(h, 404, {"error": str(exc)})
            return
        year = (query.get("year") or [""])[0] or ranges.resolve(app, "today", sites)["first"][:4]
        if not year.isdigit() or not 2000 <= int(year) <= 2100:
            raise ValueError("year is a calendar year, e.g. 2026")
        send_json(h, 200, {"year": int(year), "sites": against(app, int(year), sites)})

    @app.route("POST", "/energy/budget")
    def post_budget(h, app, path, query, body):
        claims = require(h, app, "admin")
        if not claims:
            return
        req, who = json_body(h), who_is(app, claims) or claims.get("sub")
        was, now = set_budget(app, req, who, access.scope(app, claims))
        app.accounts.record(who, client_ip(h), "yearly energy budget set", f"{req['site']} {req['year']}", was, now)
        send_json(h, 200, now or {"removed": was is not None})
