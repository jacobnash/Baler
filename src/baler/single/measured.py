"""
What a building does not measure, said where a reader draws a conclusion (#521): on the site's page, under the energy
figures and on the printed pages.

    GET /energy/measured?site=     the common measurements one building lacks for its type, and which energy its figures
                                   leave out. Any role, for the sites they reach

A building's type is its site's `primaryFunction` (the ENERGY STAR property type), or Baler's clinical, lab and
collection markers (health_safety.MARKERS). It is never guessed from a name: with none recorded, that is what is said.
A measurement counts as there when one sensor of the kind is; how many rooms have one is not looked at.
"""

from __future__ import annotations

from baler.single import access

ROOM = ("zone", "room", "space")
CO2 = ("classroom air quality (CO₂) sensors", lambda t: "co2" in t and any(r in t for r in ROOM),
       "UK Department for Education, Building Bulletin 101 (2018) sets CO₂ limits for classrooms")
PRESSURE = ("room pressure sensors", lambda t: "pressure" in t and any(r in t for r in ROOM), None)
HUMIDITY = ("room humidity sensors", lambda t: "humidity" in t and any(r in t for r in ROOM), None)
TEMP = ("room temperature sensors", lambda t: "temp" in t and any(r in t for r in ROOM), None)
# (type, words in primaryFunction (letters and digits, lower case), markers on the site, what such a building commonly measures)
TYPES = (("school", ("school", "k12", "college", "university", "adulteducation"), (), (TEMP, CO2)),
         ("hospital or clinic", ("hospital", "surgical", "urgentcare"), ("clinical",), (TEMP, PRESSURE, HUMIDITY)),
         ("laboratory", ("laboratory",), ("lab", "laboratory"), (TEMP, PRESSURE)),
         ("museum, library or archive", ("museum", "library"), ("collection",), (TEMP, HUMIDITY)))
# energy a meter can count other than electricity, by the tags on the meter
OTHER = (("gas", ("naturalGas", "gas")), ("steam", ("steam",)), ("hot water", ("hot", "hotWater")), ("chilled water", ("chilled", "chilledWater")))


def _type(rec: dict):
    f = "".join(c for c in str(rec.get("primaryFunction") or "").lower() if c.isalnum())
    return next((t for t in TYPES if any(w in f for w in t[1]) or any(rec.get(m) is not None and rec.get(m) is not False for m in t[2])), None)


def about(app, sites: list[str] | None = None) -> list[dict]:
    """[{site, dis, type, missing: [(what, why)], meters: {energy type: whether the site has such a meter}, elec}]."""
    recs = [r for r in app.backend.read_filter("site", None) if sites is None or r["id"].id in set(sites)]
    at = lambda r: getattr(r.get("siteRef"), "id", None)
    sensors, meters = {}, {}
    for r in app.backend.read_filter("point and sensor and (co2 or pressure or humidity or temp)", None):
        sensors.setdefault(at(r), []).append(r)
    for r in app.backend.read_filter("meter and equip", None):
        meters.setdefault(at(r), []).append(r)
    out = []
    for r in recs:
        s, kind = r["id"].id, _type(r)
        has = lambda t, s=s: any(any(m.get(x) is not None for x in t) for m in meters.get(s, ()))
        out.append({"site": s, "dis": str(r.get("dis") or s), "type": kind and kind[0], "known": bool(kind or r.get("primaryFunction")),
                    "missing": [(what, why) for what, there, why in (kind[3] if kind else (TEMP,)) if not any(there(p) for p in sensors.get(s, ()))],
                    "meters": {name: has(tags) for name, tags in OTHER}, "elec": has(("elec",))})
    return sorted(out, key=lambda x: x["dis"])


def _names(rows: list[dict], of: int) -> str:
    if len(rows) == of and of > 1:
        return f" at any of the {of} buildings"
    return "" if of == 1 else " at " + ", ".join(r["dis"] for r in rows[:5]) + (f" and {len(rows) - 5} more" if len(rows) > 5 else "")


def energy_says(rows: list[dict]) -> list[str]:
    """Which energy the figures for these buildings hold, and which they leave out."""
    n = len(rows)
    if not n:
        return []
    out = ["These energy figures are electricity only."]
    dark = [r for r in rows if not r["elec"]]
    if dark:
        out.append(f"No electricity meter{_names(dark, n)}.")
    seen = [f"{k}{_names([r for r in rows if r['meters'][k]], n)}" for k, _t in OTHER if any(r["meters"][k] for r in rows)]
    if seen:
        out.append(f"Metered, but not in these figures: {'; '.join(seen)}.")
    none = [f"{k}{_names(lack, n)}" for k, _t in OTHER if (lack := [r for r in rows if not r["meters"][k]])]
    if none and all(len([r for r in rows if not r["meters"][k]]) in (0, n) for k, _t in OTHER):  # the same everywhere: said once
        none = [", ".join(k for k, _t in OTHER if not rows[0]["meters"][k]) + (f" at any of the {n} buildings" if n > 1 else "")]
    if none:
        out.append(f"No meter in Baler for: {'; '.join(none)}. Any of it a building uses is not counted.")
    return out


def missing_says(rows: list[dict]) -> list[str]:
    """The common measurements these buildings lack for their type."""
    by: dict[tuple, list] = {}
    for r in rows:
        for what in r["missing"]:
            by.setdefault(what, []).append(r)
    return [f"No {what}{_names(rs, len(rows))}{f' ({why})' if why else ''}." for (what, why), rs in by.items()]


def says(app, sites: list[str] | None = None) -> list[str]:
    rows = about(app, sites)
    return energy_says(rows) + missing_says(rows)


def register(app) -> None:
    from baler.single.app import require, send_json

    @app.route("GET", "/energy/measured")
    def get_measured(h, app, path, query, body):
        claims = require(h, app)
        if not claims:
            return
        sc, site = access.scope(app, claims), (query.get("site") or [""])[0].lstrip("@")
        rows = about(app, [site]) if site and (not access.limited(sc) or sc.allows_site(site)) else []
        if not rows:
            send_json(h, 404, {"error": "no such site"})
            return
        (r,) = rows
        kind = (f"Checked as a {r['type']}." if r["type"] else
                "Only what every building needs was checked: Baler has no list for this building's type." if r["known"] else
                "Only what every building needs was checked: the site has no building type (its primaryFunction tag, e.g. K-12 School).")
        send_json(h, 200, {"site": site, "type": r["type"], "missing": missing_says(rows), "energy": energy_says(rows), "checked_as": kind})
