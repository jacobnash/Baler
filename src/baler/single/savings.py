"""
A baseline comparison as a report to file (#547): the saving in energy and money, the method, every adjustment, and the
inputs, so a person can work the figure out again from the report alone.

    GET /reports/savings?site=&baseline=&range=              a page to print. Any role, for the sites they reach
    GET /reports/savings?site=&baseline=&range=&format=csv   the same, section by section, as a file

Both are made from one list of sections (sections()), so neither says what the other doesn't. A comparison the baseline
tool shows no saving for (baler.single.mv: the model fails its checks, a closure, extrapolation, inside the uncertainty)
is a page headed "No saving is shown" with the reason: no difference, no money and no daily table is in it.

Money: the saved kWh at the site's own rate per kWh. With one rate it is that rate. With time-of-use rates the model,
which works on whole days, can't say which hours the saving fell in, so the period's average energy rate is used (its
energy charges over its kWh) and the figure is an estimate. Demand and fixed charges are never in it.
"""

from __future__ import annotations

import html
import time

from baler.single import access

DEMAND_SAYS = ("Demand and fixed charges are not in this figure. The comparison is of kWh a day, so it can't say what the "
               "month's peak kW would have been, and a fixed charge is the same either way.")


def money(t: dict | None, row: dict, kwh: float, u: float | None) -> dict:
    """`kwh` (and its uncertainty `u`) at tariff `t`, for the site whose period's energy.summary row is `row`."""
    if not t:
        return {"value": None, "says": "No tariff is set for this site, so there is no figure in money."}
    cur = t.get("currency") or "USD"
    if t.get("tou"):
        if not row.get("kwh") or row.get("cost_energy") is None:
            return {"value": None, "says": "The period has no energy cost to price this with."}
        rate = row["cost_energy"] / row["kwh"]
        basis = (f"{row['cost_energy']:,.2f} {cur} of energy charges in the period / {row['kwh']:,.1f} kWh used = "
                 f"{rate:.6f} {cur} per kWh on average")
        says = ("Estimated: the tariff has time-of-use rates, and this takes the difference to have fallen in the same hours "
                "as the period's use.")
    else:
        rate = float(t.get("energy_rate") or 0)
        basis, says = f"{rate:g} {cur} per kWh at every hour", "Priced at the tariff's one energy rate."
    return {"value": round(kwh * rate, 2), "uncertainty": None if u is None else round(u * rate, 2), "currency": cur,
            "tariff": t.get("name"), "energy_rate": round(rate, 6), "cost_basis": basis, "says": says, "estimated": bool(t.get("tou")),
            "demand_says": DEMAND_SAYS, "demand_rate": t.get("demand_rate")}


def _n(v, nd: int = 1) -> str:
    return "" if v is None else f"{round(v, nd) + 0.0:,.{nd}f}"


def sections(b: dict) -> list[tuple]:
    """The report: (title, its paragraphs, its table's head, its table's rows)."""
    m, r, lim, x, cur = b["model"], b["report"], b["limits"], b["inputs"], b["money"] or {}
    good, saved = r["finding"], (r["savings_kwh"] or 0) > 0
    out = [("Result", [r["verdict"], r["plain"]], [], [])]
    if good:
        word = "Saved" if saved else "Extra cost"
        if cur.get("value") is not None:
            out[0][1].append(f"{word}: {_n(abs(cur['value']), 2)} {cur['currency']} ± {_n(cur['uncertainty'], 2)} {cur['currency']} "
                             f"of energy charges. {cur['says']} {cur['demand_says']}")
        else:
            out[0][1].append(cur["says"])
    out.append(("Periods", [], ["", "First day", "Last day", "Days compared"],
                [["Baseline", *b["periods"]["baseline"], str(m["days"])], ["This report", *b["periods"]["report"], str(r["days"])]]))
    out.append(("Method", [
        ("IPMVP option C, whole building: the site's own electricity meters, compared with what a model of the baseline period "
        "expects for this period's days and weather. Which edition of IPMVP this follows is not confirmed."),
        (f"Model: {m['kind']}, fitted by ordinary least squares on daily kWh and chosen by its error on days held out of the fit, "
        f"from {len(m['candidates'])} candidates. {lim['says']}")], [], []))
    out.append(("Checks", [], ["Check", "This model", "Needs", "Result"],
                [[c["check"], str(c["value"]), c["limit"], f"not judged: {c.get('not_judged') or 'no figure'}" if c["ok"] is None else
                  "ok" if c["ok"] else "fails"] for c in [*m["checks"], *r["checks"]]]))
    source = {"simulated": "simulated, not measured", "estimated": "estimated by a model for the site's coordinates, not measured"}
    weather = (f"Weather: each day's heating and cooling degrees, in the model. It is {source.get(m['weather_kind'], 'measured at the site')}."
               if any(t.startswith("per ") for t in m["terms"]) else "Weather: no term for it in the chosen model.")
    left = [f"Left out as closed days with none in the baseline to compare with: {', '.join(d)}." for d in
            (m["closed_days_left_out"], r["closed_days_left_out"]) if d]
    part = [*m["partial_days_left_out"], *r["partial_days_left_out"]]
    out.append(("Adjustments", [
        weather, "Day type: weekday or weekend, where the model has that term. " + r["calendar"], *left,
        *([f"Left out, with readings for only part of the day: {', '.join(part)}."] if part else []),
        *(f"Occupancy, {s}" for s in r["occupancy_says"]),
        ("Nothing else is adjusted for. A change in floor area, equipment, hours or number of people between the two periods is in "
        "the difference unless it is listed here.")], [], []))
    out.append(("What is not measured", b["not_measured"], [], []))
    care = [*([r["overlap"]] if r["overlap"] else []), *(f"{n[0].upper()}{n[1:]}." for n in m["notes"]), *b["cautions"]]
    if care:
        out.append(("Read with care", care, [], []))
    if not good:
        return out
    co, u = x["coefficients"], r["uncertainty_terms"]
    kwh = r["savings_kwh"]
    how = [(f"Expected kWh of a day = the sum of each coefficient times that day's value of its term (the intercept's is 1). "
           f"Over the {r['days']} days below: expected {_n(r['expected_kwh'])} kWh, used {_n(r['actual_kwh'])} kWh. "
           f"{_n(r['expected_kwh'])} - {_n(r['actual_kwh'])} = {_n(kwh)} kWh {'saved' if saved else '(more used than expected)'}."),
           (f"Uncertainty: {u['formula']}, from {u['source']}. t = {u['t']} ({u['confidence_pct']} %, {u['df']} degrees of freedom), "
           f"CV = {u['cv']}, E = {_n(u['expected_kwh'])} kWh, n = {u['n']}, ρ = {u['rho']}, n′ = {u['n_eff']}, m = {u['m']}: "
           f"± {_n(r['uncertainty_kwh'])} kWh.")]
    if cur.get("value") is not None:
        how.append(f"Money: tariff {cur['tariff']}, as entered today. {cur['cost_basis']}." + (
            "" if cur.get("rates_hidden") else f" {_n(abs(kwh))} kWh x {cur['energy_rate']:g} = {_n(abs(cur['value']), 2)} {cur['currency']}. "
            f"The tariff charges {cur['demand_rate'] or 0:g} {cur['currency']} per kW of monthly peak; that is not in the figure."))
    if m["balance_points"]:
        how.append("Terms per HDD and per CDD: how far the day was below or above " + " and ".join(
            f"{k} {v:g}{(m['degree_day_unit'] or '°').replace('·day', '')}" for k, v in m["balance_points"].items() if v is not None) + ".")
    out.append(("How the figure is worked out", how, ["Term", "Coefficient (kWh a day)"], [[k, round(v, 6)] for k, v in co.items()]))
    terms = [k for k in co if k != "intercept"]
    out.append((f"Each day of the report period ({b['tz']})", [], ["Day", "Day type", *terms, "Expected (kWh)", "Used (kWh)"], x["report"]))
    out.append((f"Each day of the baseline ({b['tz']})", ["The coefficients are the least-squares fit of the kWh here on the terms beside them."],
                ["Day", "Day type", *terms, "Used (kWh)"], x["baseline"]))
    return out


def _cell(v) -> str:
    return f"{v:.6f}".rstrip("0").rstrip(".") if isinstance(v, float) else str(v)


def heading(b: dict) -> str:
    r = b["report"]
    return "No saving is shown" if not r["finding"] else "Savings report" if r["savings_kwh"] > 0 else "More energy used than expected"


def render(b: dict, who: str) -> str:
    from baler.single.dashboards import REPORT_CSS, _at, _html_table

    e = html.escape
    body = "".join(f"<h2>{e(t)}</h2>" + "".join(f"<p>{e(p)}</p>" for p in ps) + (_html_table(head, [[_cell(v) for v in row] for row in rows]) if head else "")
                   for t, ps, head, rows in sections(b))
    return (f"<!DOCTYPE html><html lang=en><head><meta charset=utf-8><title>{e(heading(b))}: {e(b['dis'])}</title><style>{REPORT_CSS}"
            f"h2{{margin-top:18px}}</style></head><body><h1>{e(heading(b))}: {e(b['dis'])}</h1><p class=meta>"
            f"{e(' to '.join(b['periods']['report']))}, days on {e(b['tz'])} time · made {e(_at(time.time(), b['tz']))} by {e(who)}</p>{body}</body></html>")


def as_csv(b: dict) -> str:
    from baler.single.exports import lines, text

    rows = [[heading(b), text(b["dis"])]]
    for t, ps, head, table in sections(b):
        rows += [[], [t], *([text(p)] for p in ps), *([[text(c) for c in head]] if head else []), *([c if isinstance(c, (int, float)) else text(c) for c in r] for r in table)]
    return "\ufeff" + lines(rows)


def register(app) -> None:
    from baler.single.app import require, send_json
    from baler.single.edit import _who

    @app.route("GET", "/reports/savings")
    def get_report(h, app, path, query, body):
        from baler.single import energy, exports, measured
        from baler.single.dashboards import send_page

        claims = require(h, app)
        if not claims:
            return
        try:
            site, b, r = energy.asked(app, access.scope(app, claims), query)
        except access.NotFound as exc:
            send_json(h, 404, {"error": str(exc)})
            return
        out = energy.baseline(app, site, b["start"], b["end"], r["start"], r["end"], detail=True)
        energy.finish(out, claims)
        out |= {"not_measured": measured.says(app, [site]), "tz": r["tz"], "periods": {"baseline": [b["first"], b["last"]], "report": [r["first"], r["last"]]}}
        if energy.hide_rates(None):  # a page to hand round
            out = energy.redact(out)
        if (query.get("format") or [""])[0] == "csv":
            exports._begin(h, "text/csv; charset=utf-8", f"savings-report-{r['first']}-to-{r['last']}.csv")
            h.wfile.write(as_csv(out).encode())
        else:
            send_page(h, render(out, _who(app, claims) or "a viewer"))
