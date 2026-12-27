"""How a KPI rolls up (#412): THE decision whether figures may be added up and whether they are bounded (rule, and
decide over it), the declaration, the 0 to 100 bound of a percentage, and the one sentence that says how a figure
was combined. kpis.py does the arithmetic; everything that decides or words a roll-up is here, so no surface
decides on its own and the words can't drift.

**One unit.** A KPI has one effective unit (resolve_members): the unit its calc declares, else the unit its output
points carry; where those points disagree there is no figure, and the reason is said. Every spelling goes through
unit_name ("pct", "Percent", "% " are %; "%rh" is %RH), and that one unit answers both questions below, feeds the
conversion (kpis) and is what every surface prints.

**May it be summed?** `rule(kpi settings, unit)` is asked by every surface that folds figures: the KPI views (site
table, portfolio, GET /kpis), the dashboard KPI tile (the KPI's own daily figures, folded and rolled up its own way only
where tile_setting allows, dashboards._kpi_marks) and chart tile (their program gets the answer as data), and through them the report and export renderers. Its rule is
calcs.may_sum, by unit: only a quantity known to add up (energy, volume, mass, a count, time, money, a temperature
difference) is ever summed; a %, a temperature, kW, an unknown unit or none is averaged, and the figure says so
(`rollup_note`). Nothing else calls may_sum outside calcs' own save-time check (calcs.no_sum).

A KPI's `kpi.rollup` declares how its members' daily figures become a site's, a period's and the portfolio's:

    sum        added up (kWh). Never a quantity rule refuses.
    mean       averaged: members each day, then the days, then the sites
    weighted   a weighted average, by `kpi.weight`: "area" (each site by its floor area) or "kpi:<name>" (each
               member's day by another KPI's figure for the same equip or site that day, such as its occupied hours)
    ratio      a ratio of totals, with `kpi.weight` "kpi:<name>" naming the denominator: the same arithmetic as
               weighted by it (a member's % times its denominator is its numerator), said as a ratio
    area_mean  weighted by area (the earlier spelling, kept)
    worst      the worst by `better`;  min, max: the lowest, the highest
    latest     each member's latest figure, averaged
    none       not rolled up: a site with several members, and the portfolio, show no combined figure

A stored roll-up that isn't one of these, or weighted/ratio with no weight, gives no figure and the reason
(`kpi.refused`), never an exception.

**Is it bounded?** (`kpi.bound`, from the same rule and the same unit.) The bound applies only where it is known
to be right:

    refuse    every KPI in % (or %RH) whose calc doesn't say `kpi.bounded: false`: absent means bounded, so a
              KPI saved before the bound existed is bounded too. A member's day, a site's figure or the portfolio's
              outside 0 to 100 is never shown as a figure, nor named as a number; it is not trusted, with the reason
              and the way out (fix the calc, or set Bounded to no if the percentage can truly pass 100).
    None      `kpi.bounded: false` (a percent of a baseline, a % change), and every unit that isn't a percentage.

A roll-up is *declared* when the calc was saved with one (`kpi.declared`, set by calcs.parse) or is an unedited
library calc (its definition equals a shipped template's, never by its name). Without it the stored roll-up is used
if rule allows it, else the mean, and the KPI carries a `rollup_note`. The routine one (nothing was made
differently from what was saved) is marked `rollup_routine`: a page says it once, with a count; a note where the
figure was made differently from what was saved stays on its KPI.
"""

from __future__ import annotations

import json
from functools import lru_cache

from baler.single import units

ROLLUPS = ("sum", "mean", "weighted", "ratio", "area_mean", "worst", "min", "max", "latest", "none")
OVER_TIME = {"sum": "sum", "mean": "mean", "area_mean": "mean", "worst": "worst", "latest": "latest",
             "min": "min", "max": "max", "none": "latest", "weighted": "weighted", "ratio": "weighted"}
TOL = 0.005  # rounding: 100.004 % is 100 %
PERCENT = ("%", "%RH")
_SPELLINGS = {"%": "%", "pct": "%", "percent": "%", "percentage": "%", "%rh": "%RH", "pctrh": "%RH",
              "percentrh": "%RH"}
# the sentences a bound says, as text the dashboard program is given too (it can't call in here)
SAYS = {
    "refuse": ("not trusted: {what} is {side}, which this percentage cannot be, so no figure is shown. Check the "
               "calc on the Calculations page; if this percentage can truly {can} (a percent of a baseline, say), set "
               "its Bounded to no"),
}
NOT_ROLLED = "This KPI is not rolled up, so there is no site or portfolio figure; see each {what}."
NO_SITE = "No site has a figure for this range."
OFF_DAY = ("This KPI's script stores {n} value{s} that {are} not daily totals (a KPI is one value per site per day, "
           "stamped at the start of the site's day). Change the script to store one value a day.")
BOUND_CLASH = ("Some calcs of this KPI say its figures stay within 0 to 100 % and others say they can pass 100, so no "
               "figure is shown. Set Bounded the same way on each of them on the Calculations page.")


def unit_name(u) -> str | None:
    """THE unit normaliser: the symbol every decision, conversion and surface uses. None for no unit."""
    if not isinstance(u, str) or not u.strip():
        return None
    u = u.strip()
    return _SPELLINGS.get(u.lower().replace(" ", "")) or units.name(u)


def percent(u) -> bool:
    return unit_name(u) in PERCENT


def weight_ok(k: dict, name: str | None = None) -> bool:
    w, r = k.get("weight"), k.get("rollup")
    return isinstance(w, str) and (w.startswith("kpi:") and len(w) > 4 and w[4:] != name or (w == "area" and r == "weighted"))


def rule(k: dict, unit: str | None) -> dict:
    """THE decision, from a KPI's settings and its one unit: {"rollup": the roll-up to use, "why": why it isn't the
    one stored (figures in this unit aren't added up) or None, "refused": why no figure can be made at all or None,
    "bound": "refuse", "confirm" or None (the module doc)}. Never raises."""
    from baler.single import calcs

    unit, stored, refused = unit_name(unit), k.get("rollup"), None
    if stored is not None and stored not in ROLLUPS:
        refused = (f"This KPI's calc asks for a roll-up that doesn't exist ({stored!r}), so no figure is shown. "
                   "Choose a roll-up for it on the Calculations page.")
    elif stored in ("weighted", "ratio") and not weight_ok(k):
        refused = (f"This KPI's calc is rolled up by {stored} but names nothing to weigh by, so no figure is shown. "
                   "Choose what to weigh it by, or another roll-up, on the Calculations page.")
    why = calcs.may_sum(unit) if stored in (None, "sum") else None
    # a percentage is bounded unless its calc says otherwise: absent means bounded (#412 review: a KPI saved before
    # the bound existed showed 2,110 % "to confirm")
    bound = "refuse" if unit in PERCENT and k.get("bounded") is not False else None
    return {"rollup": "none" if refused else "mean" if why else (stored or "sum"), "why": why, "refused": refused,
            "bound": bound}


def decide(rollup: str | None, unit: str | None) -> tuple[str, str | None]:
    """(the roll-up or fold to use, why it isn't the one asked for or None) for figures in `unit` asked to be
    combined by `rollup` (None: nothing declared, which was a sum): rule's answer for a bare roll-up."""
    r = rule({"rollup": rollup} if rollup is not None else {}, unit)
    return r["rollup"], r["why"] or r["refused"]


def bound(d: dict) -> str | None:
    """How the KPI `d` is bounded: as resolve kept it, else rule's answer for its settings and unit."""
    k = d.get("kpi") or {}
    return k["bound"] if "bound" in k else rule(k, d.get("unit"))["bound"]


def outside(v) -> bool:
    return v is not None and not (-TOL <= v <= 100 + TOL)


def not_trusted(what: str, v: float) -> str:
    """Why a percentage is not shown: which figure, and on which side of 0 to 100, never the number itself."""
    above = v > 100
    return SAYS["refuse"].format(what=what, side="above 100 %" if above else "below 0 %",
                                 can="pass 100" if above else "fall below 0")


def was_shown() -> str:
    """The prefix for a figure the bound now blanks that the last version showed (the number is not repeated)."""
    return "not trusted, though it was shown as a figure before this update"


def off_day(n: int) -> str:
    return OFF_DAY.format(n=n, s="" if n == 1 else "s", are="is" if n == 1 else "are")


def weight_kpi(k: dict) -> str | None:
    """The KPI whose figures weight this one's (weighted or ratio by kpi:<name>), or None."""
    w = k.get("weight")
    return w[4:] if k.get("rollup") in ("weighted", "ratio") and isinstance(w, str) and w.startswith("kpi:") else None


def declare(d: dict, k: dict) -> None:
    """calcs.parse's part: check the roll-up asked for (`k`) and keep it in d["kpi"]. ValueError with the reason."""
    out = d["kpi"]
    if k.get("bounded") is not None:
        if not isinstance(k["bounded"], bool) or (k["bounded"] and not percent(d.get("unit"))):
            raise ValueError("bounded is true or false, and only a KPI in % is bounded (0 to 100)")
        out["bounded"] = k["bounded"]
    if "rollup" not in k:  # not declared: calcs.parse took decide's default, and resolve says so where it is shown
        return
    out["declared"] = True
    r, w = k["rollup"], k.get("weight")
    if r in ("weighted", "ratio"):
        if not weight_ok(k, d.get("name")):
            raise ValueError("rollup weighted needs weight: \"area\" or \"kpi:<the name of another KPI>\" (each "
                             "member's hours, say); rollup ratio needs weight \"kpi:<name>\", its denominator. Choose "
                             "the KPI to weigh by (Weight, on the Calculations page)")
        out["weight"] = w
    elif w not in (None, ""):
        raise ValueError(f"weight goes with rollup weighted or ratio, not {r}")


def resolve(d: dict, unit: str | None, has_calc: bool = True, saved: dict | None = None) -> dict:
    """The definition as it is rolled up, in its one unit: the stored roll-up if rule allows it, else the mean;
    `kpi.rollup_note` says so when that isn't what was saved, or when nothing was declared (`kpi.rollup_routine`:
    the flag a person clears by saving the calc with a roll-up). `kpi.bound` is how it is bounded, `kpi.bound_from`
    who said so (calc, library or unit), `kpi.refused` why no figure can be made. Weighted by area is area_mean.
    `saved`: the definition as stored, to tell an unedited library calc."""
    k = dict(d.get("kpi") or {})
    unit = unit_name(unit)
    stored = k.get("rollup")
    lib = None
    if has_calc and (not k.get("declared") or ("bounded" not in k and unit in PERCENT)):
        lib = _shipped(json.dumps(saved if saved is not None else {x: v for x, v in d.items() if x != "sum_refused"},
                                  sort_keys=True, default=str))
    k["bound_from"] = "calc" if "bounded" in k else "library" if lib and "bounded" in lib else "unit"
    if "bounded" not in k and lib and "bounded" in lib:
        k["bounded"] = lib["bounded"]
    r = rule(k, unit)
    k["rollup"], k["bound"], note = r["rollup"], r["bound"], None
    if r["refused"]:
        k["refused"] = r["refused"]
    said = words(k["rollup"], k.get("better", "lower"), k.get("weight"))
    u = f"{unit} figures" if unit else "Figures with no unit"
    if r["why"]:
        note = (f"{u} can't be added up, so they are averaged over days and sites"
                + (", not added up as the calc says." if has_calc and stored else "."))
    elif not has_calc:
        note = f"A script stores this KPI and nothing says how to combine its figures, so they are {said}."
    elif not k.get("declared") and lib is None and not r["refused"]:
        note, k["rollup_routine"] = f"No roll-up was chosen for this KPI, so its figures are {said}.", True
    if k["rollup"] == "weighted" and k.get("weight") == "area":
        k["rollup"] = "area_mean"
    if note:
        k["rollup_note"] = note + (" If that is wrong, save the calc with the roll-up you mean." if has_calc
                                   else " To choose, make it a calc with the roll-up you mean.")
    return {**d, "unit": unit, "kpi": k}


def resolve_members(ms: list[dict]) -> list[dict]:
    """kpis.members' last step: each member's definition resolved against its KPI's ONE effective unit: the unit
    its calc declares, else the unit its output points carry (a script's point: its own). A calc that declares none
    and whose points disagree has no figure, and says why."""
    by: dict = {}
    for m in ms:
        by.setdefault(m["calc"], set()).add(m["unit"])
    out = []
    for m in ms:
        d = m["def"]
        eff, clash = unit_name(d.get("unit")), None
        if eff is None and m["calc"] is not None:
            us = by[m["calc"]]
            if len(us) == 1:
                eff = next(iter(us))
            else:
                clash = ("This KPI's calc has no unit and its points carry different ones: "
                         + ", ".join(sorted(u or "no unit" for u in us)) + ". No figure is shown. Give the calc a "
                         "unit on the Calculations page.")
        elif eff is None:
            eff = m["unit"]
        d = resolve(d, eff, m["calc"] is not None, m.get("saved"))
        if clash:
            d["kpi"]["refused"] = clash
        out.append({**m, "def": d})
    if len({bound(m["def"]) for m in out}) > 1:  # one bound a KPI, as one unit: else nothing says which is right
        # (absent is bounded, as rule says: only a calc that says Bounded no against one that doesn't disagree)
        for m in out:
            m["def"]["kpi"].setdefault("refused", BOUND_CLASH)
    return out


@lru_cache(maxsize=512)
def _shipped(definition: str) -> dict | None:
    """The kpi settings of the library template this stored definition equals (the current one, or an earlier
    shipped one), or None: not from the library, or edited by its owner, which makes it hand-made. Decided by the
    definition (calc_library.matches), never by the name alone."""
    from baler.single import calc_library

    m = calc_library.matches({"definition": json.loads(definition)})
    if not m or (m["differs"] and m["version"] is None):
        return None
    return dict(calc_library.definition(m["key"]).get("kpi") or {})


def pooled(pairs: list[tuple[float, float]]) -> float | None:
    """The weighted mean of (value, weight) pairs: with a member's denominator as its weight, the ratio of the
    summed numerators to the summed denominators. Never outside the values' own range."""
    tw = sum(w for _v, w in pairs)
    return sum(v * w for v, w in pairs) / tw if tw > 0 else None


def weigh(pairs: list[tuple[float, float | None]], by: str) -> tuple[float | None, float, str | None]:
    """One day's (value, weight) pairs pooled: (the figure, the total weight, why there is none). A member with no
    weight or a zero one contributes nothing and the day still counts; a day where every weight is zero or missing
    has no figure; a negative weight refuses the day."""
    ws = [(v, w or 0.0) for v, w in pairs]
    neg = next((w for _v, w in ws if w < 0), None)
    if neg is not None:
        return None, 0.0, f"a negative {by} figure that day ({neg:g}): a weight can't be below 0"
    tw = sum(w for _v, w in ws)
    if not tw > 0:
        return None, 0.0, f"no {by} figure that day to weigh it by"
    return pooled(ws), tw, None


def words(rollup: str, better: str = "lower", weight: str | None = None) -> str:
    """The roll-up as a verb phrase: "averaged", "added up", "weighted by floor area"."""
    by = "floor area" if weight == "area" else (weight or "")[4:]
    return {"sum": "added up", "mean": "averaged", "area_mean": "averaged, weighted by floor area",
            "weighted": f"averaged, weighted by {by}", "ratio": f"taken as a ratio of totals over {by}",
            "worst": f"the worst ({'highest' if better == 'lower' else 'lowest'}) taken", "min": "the lowest taken",
            "max": "the highest taken", "latest": "each one's latest figure averaged",
            "none": "not rolled up"}.get(rollup, rollup)


def noun(d: dict, n: int) -> str:
    """What a KPI's members are, from its calc's targets: zones, meters, sites, equips; a script's points."""
    t = str(d.get("targets") or "")
    w = ("point" if not t.strip() else "site" if t.strip().startswith("site") else "zone" if ("zone" in t or "vav" in t)
         else "meter" if "meter" in t else "equip")
    return w if n == 1 else w + "s"


def _of(n: int, of: int, what: str) -> str:
    return f"{n} {what}" if n == of else f"{n} of {of} {what}"


def _one(what: str) -> str:
    return "the one site's figure" if what == "site" else f"the figure of its one {what}"


def across(k: dict, n: int, of: int, what: str) -> str:
    """One level in words: "average across 12 of 14 zones, weighted by Occupied hours"."""
    r, better = k.get("rollup", "sum"), k.get("better", "lower")
    by = "floor area" if r == "area_mean" or k.get("weight") == "area" else (k.get("weight") or "")[4:]
    who = _of(n, of, what)
    if r == "none":
        return f"not rolled up: each of the {of} {what} keeps its own figure" if of > 1 else _one(what)
    if of == 1 and n == 1:
        return _one(what)
    return {"sum": f"total of {who}", "mean": f"average across {who}",
            "area_mean": f"average across {who}, weighted by floor area",
            "weighted": f"average across {who}, weighted by {by}",
            "ratio": f"ratio of totals across {who}: each one's figure weighted by its {by}",
            "worst": f"worst ({'highest' if better == 'lower' else 'lowest'}) of {who}",
            "min": f"lowest of {who}", "max": f"highest of {who}",
            "latest": f"average of the latest figure of {who}"}[r]


def over_days(k: dict, n: int, of: int) -> str:
    r, better = k.get("rollup", "sum"), k.get("better", "lower")
    days = _of(n, of, "day" if of == 1 else "days")
    return {"sum": f"added up over {days}", "mean": f"averaged over {days}",
            "weighted": f"averaged over {days} with the same weights",
            "worst": f"the worst ({'highest' if better == 'lower' else 'lowest'}) of {days}",
            "min": f"the lowest of {days}", "max": f"the highest of {days}",
            "latest": f"the latest of {days}"}[OVER_TIME[r]]


def _days_said(k: dict) -> str:
    """How a site's days are combined, as the end of a sentence: "averaged over the days"."""
    hi = "highest" if k.get("better", "lower") == "lower" else "lowest"
    return {"sum": "added up over the days", "mean": "averaged over the days",
            "weighted": "averaged over the days with the same weights", "worst": f"then the worst ({hi}) day",
            "min": "then the lowest day", "max": "then the highest day",
            "latest": "then the latest day"}[OVER_TIME[k.get("rollup", "sum")]]


def site_text(d: dict, row: dict) -> str:
    """How one site's figure was rolled up: "Average across 12 of 14 zones each day, averaged over 30 of 31 days"."""
    k = d.get("kpi") or {}
    n, of = row.get("members_counted", 0), row.get("members", 0)
    if k.get("rollup") == "none" and of > 1:
        return NOT_ROLLED.format(what=noun(d, 1))
    if of and not n:
        return f"No {noun(d, 1)} has a figure for this range."
    out = f"{across(k, n, of, noun(d, of))} each day, {over_days(k, row['days_counted'], row['days_in_range'])}"
    return out[0].upper() + out[1:] + "."


def portfolio_text(d: dict, rows: list[dict], counted: int) -> str:
    """How the portfolio's figure was rolled up, with how many sites and members it covers: "Average across 2
    sites. Each site's figure is the average across 4 of 5 zones each day, averaged over the days."."""
    k = d.get("kpi") or {}
    n, of = sum(r.get("members_counted", 0) for r in rows), sum(r.get("members", 0) for r in rows)
    if k.get("rollup") == "none":
        return NOT_ROLLED.format(what=noun(d, 1))
    if not counted:
        return NO_SITE
    hi = "highest" if k.get("better", "lower") == "lower" else "lowest"
    days = {"sum": "added up", "mean": "averaged", "weighted": "averaged with the same weights",
            "worst": f"at their worst ({hi})", "min": "at their lowest", "max": "at their highest",
            "latest": "at their latest"}[OVER_TIME[k.get("rollup", "sum")]]
    if len(rows) == 1:  # one site: its own figure, said once
        if of > 1:
            return f"The site's figure is the {across(k, n, of, noun(d, of))} each day, {_days_said(k)}."
        return f"The site's figure, its days {days}."
    out = across(k, counted, len(rows), "sites")
    out = out[0].upper() + out[1:]
    if of > len(rows):  # sites with several members: how those were combined, and how many of them
        return f"{out}. Each site's figure is the {across(k, n, of, noun(d, of))} each day, {_days_said(k)}."
    return f"{out}, each site's days {days}."


def sites_of(n: int, of: int | None = None) -> str:
    """"3 sites", or "1 of 2 sites" where some have no figure, as the portfolio line counts them."""
    of = n if of is None or of < n else of
    return f"{n} site{'' if of == 1 else 's'}" if n == of else f"{n} of {of} sites"


def _span(days: int | None) -> str:
    return "the range shown" if not days else "the day shown" if days == 1 else f"the {days} days shown"


def tile_text(d: dict, n: int, days: int | None = None, of: int | None = None) -> str:
    """A KPI tile's one line, made from the KPI's own roll-up (never the tile's), true for the range shown:
    "Total for the 4 days shown, added up across 3 sites."."""
    k = d.get("kpi") or {}
    r, better = k.get("rollup", "sum"), k.get("better", "lower")
    if r == "none":
        return NOT_ROLLED.format(what=noun(d, 1))
    if not n:
        return NO_SITE
    hi = "highest" if better == "lower" else "lowest"
    lead = {"sum": "Total for", "mean": "Average of the daily figures over",
            "weighted": "Weighted average of the daily figures over", "latest": "Latest daily figure in",
            "worst": f"Worst ({hi}) daily figure in", "min": "Lowest daily figure in",
            "max": "Highest daily figure in"}[OVER_TIME[r]]
    sites = sites_of(n, of)
    how = {"sum": f"added up across {sites}", "mean": f"averaged across {sites}", "latest": f"averaged across {sites}",
           "area_mean": f"averaged across {sites}, weighted by floor area",
           "weighted": f"averaged across {sites}, weighted by {(k.get('weight') or '')[4:]}",
           "ratio": f"taken as a ratio of totals over {(k.get('weight') or '')[4:]} across {sites}",
           "worst": f"then the worst of {_some(n, of)}", "min": f"then the lowest of {_some(n, of)}",
           "max": f"then the highest of {_some(n, of)}"}[r]
    return f"{lead} {_span(days)}, {how}."


_FOLD = {"last": "the latest day", "sum": "each site's total over the days", "mean": "each site's average day",
         "min": "each site's lowest day", "max": "each site's highest day"}
_HOW = {"sum": "added up across sites", "mean": "averaged across sites", "min": "then the lowest site",
        "max": "then the highest site"}
_HOW_ALONE = {"sum": "its sites added up", "mean": "its sites averaged", "min": "the lowest site",
              "max": "the highest site"}


def _was(fold: str | None, how: str | None) -> str:
    """What a tile was set to show, as the end of "This tile was set to show ...": "each site's average day, added
    up across sites", "its sites added up"."""
    if not fold:
        return _HOW_ALONE.get(how, how or "")
    f = _FOLD.get(fold, fold)
    return f"{f}, {_HOW.get(how, how)}" if how else f


# a KPI tile's own settings (dashboards FOLDS, and its roll-up across sites), as the KPI's roll-up says them
_OWN_FOLD = {"sum": "sum", "mean": "mean", "latest": "last", "min": "min", "max": "max"}
_OWN_HOW = {"sum": "sum", "mean": "mean", "latest": "mean", "min": "min", "max": "max"}
_TILE_FOLD = {"sum": "Total for {span}", "mean": "Each site's average day over {span}", "last": "Each site's latest day",
              "max": "Each site's highest day over {span}", "min": "Each site's lowest day over {span}",
              None: "Each site's figure for {span}"}
_TILE_HOW = {"sum": "added up across {sites}", "mean": "averaged across {sites}", "min": "then the lowest of {some}",
             "max": "then the highest of {some}"}


def _some(n: int, of: int | None = None) -> str:
    """The sites a highest, lowest or worst is taken of: "3 sites", or "the 1 site with a figure (of 2)"."""
    of = n if of is None or of < n else of
    if n == of:
        return f"{n} site{'' if n == 1 else 's'}"
    return f"the {n} site{' with a figure' if n == 1 else 's with a figure'} (of {of})"


def own_words(k: dict, n: int, of: int | None = None) -> str:
    """A KPI tile's short line for the KPI's own roll-up across sites: "averaged across 2 sites", "the highest of the
    1 site with a figure (of 2)"."""
    r, better = k.get("rollup", "sum"), k.get("better", "lower")
    if r == "none":
        return words(r)
    if not n:
        return NO_SITE
    sites, by = sites_of(n, of), "floor area" if r == "area_mean" or k.get("weight") == "area" else (k.get("weight") or "")[4:]
    return {"sum": f"added up across {sites}", "mean": f"averaged across {sites}", "latest": f"averaged across {sites}",
            "area_mean": f"averaged across {sites}, weighted by floor area",
            "weighted": f"averaged across {sites}, weighted by {by}",
            "ratio": f"taken as a ratio of totals over {by} across {sites}",
            "worst": f"the worst ({'highest' if better == 'lower' else 'lowest'}) of {_some(n, of)}",
            "min": f"the lowest of {_some(n, of)}", "max": f"the highest of {_some(n, of)}"}.get(r, words(r))


def _own(k: dict) -> tuple[str | None, str | None]:
    """The KPI's own roll-up as a tile's (fold over days, roll-up across sites); None where no tile setting is it
    (a weighted day, sites weighted by area or another KPI)."""
    r, hi = k.get("rollup", "sum"), "max" if k.get("better", "lower") == "lower" else "min"
    return {**_OWN_FOLD, "worst": hi}.get(OVER_TIME.get(r, r)), {**_OWN_HOW, "worst": hi}.get(r)


def tile_setting(t: dict, d: dict, unit: str | None, why_not: str | None = None, said: bool = False) -> dict:
    """THE decision for a KPI tile's own fold (over days) and roll-up (across sites) (#412): honoured wherever the
    result is a truthful statistic of the KPI page's own daily figures. {"use": fold and roll-up to make the tile's
    figure with, or False for the KPI's own figure; "fold", "rollup": what to use; "note": the line that says a
    setting can't be used, and why, or None}. A setting the tile doesn't carry is the KPI's own.

    Over days: an addable KPI (rolled up by sum, in a unit that adds up) takes any (sum: the range's total, mean:
    the average day, last: the latest day, max/min); any other KPI any but sum. Across sites: sum only for an
    addable KPI, mean, min and max for any, except that a KPI weighted across sites (by area, by another KPI, a
    ratio) is only combined its own way, or as the lowest or highest site. `why_not`: why the KPI's figures can't be
    taken day by day at all (divided by something summed over the range, in several currencies). `said`: the KPI's
    own note already says its unit can't be added up (not said twice)."""
    k = d.get("kpi") or {}
    own = k.get("rollup", "sum")
    if own == "none":
        return {"use": False, "fold": None, "rollup": None, "note": old_setting(t, d, unit)}
    of, oh = _own(k)
    fold, how = t.get("fold"), t.get("rollup")
    f, h = fold or of, how or oh
    # "last" is one day for the whole tile (day_of), which the KPI's own "latest" is not: said, it is honoured
    if f == of and h == oh and fold != "last":
        return {"use": False, "fold": f, "rollup": h, "note": None}
    adds = own == "sum" and rule({"rollup": "sum"}, unit)["why"] is None
    why = None
    if why_not:
        why = why_not
    elif "sum" in (f, h) and not adds:
        why = ("a sum of its figures would be wrong" if said and rule({"rollup": "sum"}, unit)["why"] else
               f"{unit + ' figures' if unit else 'figures with no unit'} can't be added up"
               if rule({"rollup": "sum"}, unit)["why"] else "this KPI isn't rolled up by adding its figures")
    elif oh is None and h not in ("min", "max"):
        why = (f"this KPI's sites are only ever {words(own, k.get('better', 'lower'), k.get('weight'))} (its own "
               "figure) or taken as the lowest or highest site")
    if why is None:
        return {"use": True, "fold": f, "rollup": h, "note": None}
    return {"use": False, "fold": of, "rollup": oh,
            "note": f"This tile was set to show {_was(fold, how)}. That setting is not used: {why}, so the tile shows "
                    "the KPI's own figure."}


def tile_line(s: dict, n: int, days: int | None = None, of: int | None = None) -> str:
    """A KPI tile's one line where it shows its own fold and roll-up (tile_setting's "use"): "Each site's average day
    over the 366 days shown, added up across 3 sites."."""
    if not n:
        return NO_SITE
    if s["fold"] == "last" and s.get("day"):  # one day for the whole tile
        return f"Figures for {day_text(s['day'])}, {tile_words(s, n, of)}."
    return f"{_TILE_FOLD[s['fold']].format(span=_span(days))}, {tile_words(s, n, of)}."


def tile_words(s: dict, n: int, of: int | None = None) -> str:
    """The short line of tile_line's roll-up across sites: "added up across 3 sites"."""
    return _TILE_HOW[s["rollup"]].format(sites=sites_of(n, of), some=_some(n, of)) if n else NO_SITE


def day_text(day: str) -> str:
    """A site-local day as the pages write one: "3 Jun 2026"."""
    from datetime import date

    d = date.fromisoformat(day)
    return f"{d.day} {d:%b %Y}"


def day_of(sites: list[dict]) -> str | None:
    """The one day a tile's "latest day" shows: the most recent day in the range on which a site counted on the KPI
    page has a figure the page counts (each site's `daily`, kpis.kpi(daily=True))."""
    return max((d for x in sites for d, _v in (x.get("daily") or [])), default=None)


def why_no_day(x: dict, day: str | None) -> str:
    """Why the KPI page counts no figure for site row `x` on `day` (None: no day in the range has one), in its own
    words: switched off past its freshness budget, still in progress where the site is, left out as partial."""
    if x.get("switched_off_stale"):
        return x["switched_off_stale"]
    if day is None:
        return x.get("not_shown") or "no day in this range has a figure"
    for why, ds in (x.get("excluded") or {}).items():
        if day in ds:
            return ("the day is still in progress, so it is left out" if why == "in progress" else
                    f"a partial day, left out ({why})" if why != "partial" else "a partial day, left out")
    for why, ds in (x.get("unweighed") or {}).items():
        if day in ds:
            return why
    if x.get("tz"):
        from datetime import datetime
        from zoneinfo import ZoneInfo

        try:
            if datetime.now(ZoneInfo(x["tz"])).date().isoformat() <= day:  # the day hasn't ended where the site is
                return "the day is still in progress there, so it has no figure yet"
        except (KeyError, ValueError):
            pass
    return "no figure was stored for it"


def counted_text(sites: list[dict]) -> str | None:
    """Where sites count fewer days than the range holds, said once: "S1 counts 3 of the 4 days: 1 partial day left
    out."; sites said alike are named together. None where every site counts every day."""
    said: dict[str, list[str]] = {}
    for x in sites:
        n, of = x.get("days_counted") or 0, x.get("days_in_range") or 0
        if x.get("value") is None or not of or n >= of:
            continue
        ex = x.get("excluded") or {}
        busy = len(ex.get("in progress") or [])
        part = sum(len(v) for w, v in ex.items() if w != "in progress")
        unw = sum(len(v) for v in (x.get("unweighed") or {}).values())
        rest = of - n - busy - part - unw
        parts = ([f"{busy} day still in progress" if busy == 1 else f"{busy} days still in progress"] if busy else []) + \
            ([f"{part} partial day{'' if part == 1 else 's'}"] if part else []) + \
            ([f"{unw} day{'' if unw == 1 else 's'} with no weight"] if unw else [])
        tail = f"{n} of the {of} days: " + "; ".join(
            ([" and ".join(parts) + " left out"] if parts else []) + ([f"no figure on {rest} day{'' if rest == 1 else 's'}"] if rest > 0 else []))
        said.setdefault(tail, []).append(str(x.get("dis")))
    out = []
    for tail, who in said.items():
        names = who[0] if len(who) == 1 else f"{', '.join(who[:-1])} and {who[-1]}"
        out.append(f"{names} count{'s' if len(who) == 1 else ''} {tail}.")
    return " ".join(out) or None


def fold_days(xs: list[float], fold: str | None) -> float | None:
    """One site's daily figures (in order) as a tile's fold takes them."""
    if not xs:
        return None
    return {"sum": sum, "last": lambda v: v[-1], "max": max, "min": min}.get(fold, lambda v: sum(v) / len(v))(xs)


def fold_sites(xs: list[float], how: str) -> float | None:
    """Sites' figures as a tile's roll-up takes them."""
    if not xs:
        return None
    return {"sum": sum, "max": max, "min": min}.get(how, lambda v: sum(v) / len(v))(xs)


def old_setting(t: dict, d: dict, unit: str | None, said: bool = False) -> str | None:
    """The one line a tile of a KPI that isn't rolled up says when it carries a fold or roll-up: there is no figure
    to fold. None when it carries none."""
    fold, how = t.get("fold"), t.get("rollup")
    if not (fold or how):
        return None
    return (f"This tile was set to show {_was(fold, how)}. That setting is not used: this KPI is not rolled up, so "
            "there is no figure to fold.")


def differ_text(name: str, ms: list[dict]) -> str:
    """Why calcs of one name can't be combined, in plain words."""
    said = sorted({f"calc {m['calc']} has its figures {words((m['def'].get('kpi') or {}).get('rollup', 'sum'))} with "
                   f"{(m['def'].get('kpi') or {}).get('better', 'lower')} better" for m in ms})
    return (f"The calcs named {name!r} combine their figures differently, so no combined figure is shown: "
            f"{'; '.join(said)}. Give them the same roll-up and the same \"better\" on the Calculations page.")
