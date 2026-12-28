"""Conformance for the tagging workbench: a validator ranked by damage, the Haystack 3 and vendor forms mapped
to Haystack 4, the import report per source with its fixes, and the optional model export for other tools.

The validator judges each record against what Baler's rules, calcs and KPIs need, not against a schema
for its own sake: a problem is ranked by how much it hides (a point with no equipment is invisible to every
equipment-scoped rule; an unknown tag on an otherwise good point hides nothing). Each problem says which
rule-pack rules, installed rules and calcs can't see the record because of it, and carries the change
operations (tagchanges) that fix it in one click, where the fix is certain enough to offer.

Every finding is made from the record as it is. The fixes for an untagged point, a point with no function
and an equip of no known kind need an answer to "what is it?": they are offered only when the suggestion
engine (baler.single.tagging, optional and experimental) is there and at least SHOW_AT sure of one.

Plain marker tags stay valid: a tag Haystack 4 doesn't define is reported for information only. The
record's Xeto spec is never shown; `export_xeto` writes one for tools that want it.
"""

from __future__ import annotations

import re
from collections import Counter, defaultdict

from baler.single import tagbase
from baler.single import tagvocab as tv

# damage: 3 = rules, calcs and KPIs can't see it; 2 = some can't, or they read it wrong; 1 = cosmetic / info
SEVERITY = {"untagged": 3, "no_equip": 3, "equip_untyped": 3, "equip_no_site": 3, "no_function": 3, "unit_conflict": 3,
            "h3_form": 2, "unknown_kind": 2, "unit_missing": 2, "kind_wrong": 2, "duplicate": 2, "no_airref": 1,
            "not_haystack": 1, "dead": 2, "stuck": 2, "two_functions": 2, "meter_total": 1,
            "naming": 1}
WORDS = {"untagged": "no tags: nothing can find it", "no_equip": "not on any equipment", "equip_untyped": "equipment of no known kind",
         "equip_no_site": "equipment on no site", "no_function": "not marked sensor, command or setpoint",
         "unit_conflict": "unit doesn't fit what it measures", "h3_form": "Haystack 3 or vendor tag form",
         "unknown_kind": "tags don't say what the point is", "unit_missing": "no unit",
         "kind_wrong": "value type doesn't fit", "duplicate": "the same object twice", "no_airref":
             "no air handler linked", "not_haystack": "tag Haystack 4 doesn't define", "dead": "no recent data",
         "stuck": "value stuck", "two_functions": "more than one of sensor, cmd, sp and synthetic",
         "meter_total": "a meter's energy not marked as a total", "naming": "name doesn't follow your pattern"}
# what each problem breaks, and what to do about it
RULES = {
    "untagged": ("A point says what it is in tags.", "Tag it by name, or edit its tags."),
    "no_equip": ("A point is on a piece of equipment.", "Move it onto its equipment."),
    "equip_untyped": ("Equipment says what kind it is.", "Set its kind under Equipment."),
    "equip_no_site": ("Equipment is on a site.", "Put it on its site."),
    "no_function": ("A point is exactly one of sensor, cmd, sp or synthetic.", "Pick one of sensor, cmd, sp."),
    "two_functions": ("A point is exactly one of sensor, cmd, sp or synthetic.", "Pick one, and take the others off."),
    "unit_conflict": ("A point's unit fits what it measures.", "Correct the unit, or the tag that says what it measures."),
    "unit_missing": ("A measured number has a unit.", "Set the unit the controller sends."),
    "h3_form": ("Tags are in Haystack 4 form.", "Use the tags listed instead."),
    "unknown_kind": ("A point's tags say what it measures or drives, and where.",
                     "Add what it measures (temp, pressure, flow) and where (zone, discharge, return)."),
    "kind_wrong": ("A point's value type is the one it sends.", "Set kind to the type its values have."),
    "duplicate": ("A point is in the model once.", "Mark the copy, or remove it."),
    "no_airref": ("A terminal unit names the air handler that serves it.", "Set its airRef."),
    "not_haystack": ("Tags are ones Haystack 4 defines.", "Check the spelling; a tag of your own may stay."),
    "dead": ("A point has recent data.", "Check its connection and its controller."),
    "stuck": ("A point's value moves.", "Check the sensor."),
    "meter_total": ("A meter's running total is marked total.", "If its value only counts up, add the tag total."),
    "naming": ("Point names follow the site's own pattern.", "Rename the point, or correct the pattern."),
}

# Haystack 3 and vendor spellings -> Haystack 4 markers (water context handled in h4_form)
H3_MAP = {"temperature": ["temp"], "setpoint": ["sp"], "command": ["cmd"], "humid": ["humidity"],
          "status": ["run", "sensor"], "heating": ["heat"], "cooling": ["cool"], "occ": ["occupied"],
          "chilledWaterPlant": ["chilled", "water", "plant"], "hotWaterPlant": ["hot", "water", "plant"],
          "steamPlant": ["steam", "plant"], "elecMeter": ["elec", "meter"], "fanPowered": ["fan"],
          "co2e": ["co2"], "pressureDependent": ["pressureDependent"]}
_SRC = set(tagbase.SRC_TAGS) | {"bacnetCommandable", "bacnetActiveText", "bacnetInactiveText", "bacnetMinPresValue",
                                "bacnetMaxPresValue", "bacnetCovIncrement", "bacnetStructuredView", "bacnetVendorName",
                                "bacnetModelName", "bacnetLocation", "windrowSite", "windrowInstance", "brickClass",
                                "brickHasPart", "brickFeeds", "bid", "navId", "spec", "calcId", "computed",
                                "importIssue", "duplicateOf", "weatherSimulated", "signal"}
_DEFINING = tv.QUANTITY | tv.FUNCTION | tv.STATE | {"valve", "damper", "fan", "filter", "heat", "cool", "reheat"}


def h4_form(markers: set[str]) -> tuple[set[str], list[str]]:
    """Markers in Haystack 4 form, and what was mapped (supply/return by air or water, H3 words, vendor
    camelCase compounds like zoneAirTemp split into their tags)."""
    out, why = set(), []
    water = bool(markers & {"water", "chilled", "hot", "condenser", "chilledWater", "hotWater"})
    known = tv.protos()["tags"]
    for m in markers:
        if m == "supply":
            out.add("leaving" if water else "discharge")
            why.append(f"supply -> {'leaving' if water else 'discharge'}")
        elif m == "return" and water:
            out.add("entering")
            why.append("return (water) -> entering")
        elif m in H3_MAP:
            out |= set(H3_MAP[m])
            why.append(f"{m} -> {' '.join(H3_MAP[m])}")
        elif m not in known and m not in _SRC and re.fullmatch(r"[a-z]+(?:[A-Z][a-z0-9]*)+", m):
            parts = [p.lower() for p in re.findall(r"[a-z]+|[A-Z][a-z0-9]*", m)]
            parts = [{"temperature": "temp", "setpoint": "sp", "command": "cmd"}.get(p, p) for p in parts]
            if all(p in known for p in parts):
                out |= set(parts)
                why.append(f"{m} -> {' '.join(parts)}")
            else:
                out.add(m)
        else:
            out.add(m)
    return out, why


def _pack_rules():
    from baler.single import rule_packs

    return [(r["key"], r["name"], r["filter"]) for p in rule_packs.PACKS for r in p["rules"]]


def _installed(app) -> tuple[list, list]:
    """(rules, calc input filters) installed on this server: [(name, filter)]."""
    from baler.single import alarms, calcs

    rules = [(r["name"], r["filter"]) for r in alarms.rules(app, enabled_only=True)]
    cf = []
    with app.pool.connection() as conn:
        for cid, d in calcs._all(conn).items():
            for name, spec in (d.get("inputs") or {}).items():
                f = spec.get("filter") or spec.get("all")
                if f:
                    cf.append((f"{d.get('name') or cid} ({d.get('shape')}): {name}", f))
    return rules, cf


def blind(now: set[str], fixed: set[str], rules, installed_rules, calc_inputs) -> dict:
    """Who can't see the record because of the problem: what matches it fixed and not as it is."""
    def hit(f):
        return tagbase.matches(fixed, f) and not tagbase.matches(now, f)

    return {"pack_rules": [n for _k, n, f in rules if hit(f)], "rules": [n for n, f in installed_rules if hit(f)],
            "calcs": [n for n, f in calc_inputs if hit(f)]}


def validate(app, snap: dict | None = None, ident: dict | None = None, site: str | None = None,
             naming: str | None = None) -> dict:
    """Every problem on every site, equip and point, ranked by damage then by how many rules it hides:
    {problems: [{id, dis, kind, code, words, rule, do, severity, detail, blind, fix: [ops] | None}], counts,
    conformance: {points, conforming, share, equips, ...}}. `naming`: a name pattern of the owner's (tagops) every
    point's name should match."""
    from baler.single import tagops

    named = tagops.compile_pattern(naming)[0] if naming else None
    snap = snap or tagbase.snapshot(app, site)
    ident = ident or tagbase.identify(app, snap)
    show_at = ident.get("show_at")
    show_at = 2.0 if show_at is None else show_at  # no engine: no suggestion is sure enough
    rules = _pack_rules()
    inst_rules, calc_inputs = _installed(app)
    pts, eqs = snap["points"], snap["equips"]
    probs = []
    known = tv.protos()["tags"]
    pick = {" ".join(e["markers"]) for e in tv.picklist()}
    dups = {i: g for g in tagbase.duplicates(snap) for i in g[1:]}
    bad_points: set[str] = set()

    def add(rid, kind, code, detail, now=None, fixed=None, fix=None, suggest=None):
        rec = pts.get(rid) or eqs.get(rid) or {}
        b = blind(now, fixed, rules, inst_rules, calc_inputs) if now is not None and fixed is not None else \
            {"pack_rules": [], "rules": [], "calcs": []}
        probs.append({"id": rid, "uri": rec.get("uri"), "dis": rec.get("dis") or rec.get("name"), "kind": kind,
                      "code": code, "words": WORDS[code], "rule": RULES[code][0],
                      "do": RULES[code][1], "severity": SEVERITY[code], "detail": detail, "blind": b,
                      "fix": fix, "suggest": suggest})
        if kind == "point" and SEVERITY[code] >= 2:
            bad_points.add(rid)

    for eid, e in eqs.items():
        ms = set(e["markers"])
        t = tagbase.existing_type(ms)
        if not t and "weatherStation" not in ms:  # a kind of its own, that Baler makes itself (weather.py)
            g = ident["equips"].get("e:" + eid, {})
            sug = (g.get("type") or {}).get("type") if (g.get("type") or {}).get("confidence", 0) >= show_at \
                else None  # unsure: no one-click answer (the workbench asks)
            fix = [{"op": "tags", "id": e["uri"], "set": {m: True for m in tagbase.equip_markers(snap, g, sug)}}] \
                if sug else None
            add(eid, "equip", "equip_untyped", f"suggested: {tv.EQUIP_WORDS_PLAIN.get(sug, 'none')}" if sug else
                "its name suggests: " + tv.EQUIP_WORDS_PLAIN[likely] if (likely := tagops.type_from_name(e["dis"])) else
                "no suggestion", set(), {sug} if sug else set(), fix)
        if not e.get("site"):
            cands = [x["uri"] for x in snap["sites"].values() if e.get("src_site") and x["dis"] == e["src_site"]] \
                or ([x["uri"] for x in snap["sites"].values()] if len(snap["sites"]) == 1 else [])
            add(eid, "equip", "equip_no_site", "every site's KPIs and dashboards leave it out", None, None,
                [{"op": "site", "id": e["uri"], "site": cands[0]}] if cands else None)
        if t in ("vav", "fcu") and "airRef" not in e["tags"]:
            add(eid, "equip", "no_airref", "the air handler's faults can't be traced to its zones")
    for pid, p in pts.items():
        if "computed" in p["markers"]:
            continue
        ms = set(p["markers"]) - {"point", "his", "writable", "cur"}
        sug = ident["points"].get(pid)
        if sug and sug["confidence"] < show_at:
            sug = None  # unsure: no one-click answer (the workbench asks)
        sm = set((sug or {}).get("markers") or [])
        if not p.get("equip"):
            add(pid, "point", "no_equip", "rules and calcs that look by equipment don't see it",
                ms | {"_x"}, ms | {"_x"}, None)
            probs[-1]["blind"] = {"pack_rules": [n for _k, n, f in rules if "equipRef" in f and
                                                 tagbase.matches(ms | sm, f)], "rules": [], "calcs": []}
        h4, why = h4_form(ms)
        if why:
            fix = [{"op": "tags", "id": p["uri"], "set": {m: True for m in h4 - ms},
                    "remove": sorted(ms - h4)}]
            add(pid, "point", "h3_form", "; ".join(why), ms, h4, fix)
            ms = h4
        if named and named.fullmatch(p["name"]) is None and "weather" not in ms:
            add(pid, "point", "naming", f"{p['name']} is not like {naming}")
        if len(ms & tv.ONE_OF) > 1:
            add(pid, "point", "two_functions", " and ".join(sorted(ms & tv.ONE_OF)))
        if {"elec", "energy"} <= ms and "total" not in ms and "meter" in (eqs.get(p.get("equip")) or {}).get("markers", ()):
            add(pid, "point", "meter_total", "a register that counts up is a total; energy per interval is not")
        if ms and not ms & tv.ONE_OF:
            fixed = ms | ({f for f in sm & tv.FUNCTION} or {"sensor"})
            fix = [{"op": "tags", "id": p["uri"], "set": {f: True for f in fixed - ms}}] if sm & tv.FUNCTION else None
            add(pid, "point", "no_function", f"suggested: {(sug or {}).get('words') or 'sensor'}"
                if ident.get("show_at") is not None else "sensor, command or setpoint? (no suggestion)", ms, fixed, fix)
        elif not ms:
            fix = [{"op": "tags", "id": p["uri"], "set": {m: True for m in sm}}] if sm else None
            add(pid, "point", "untagged", f"suggested: {(sug or {}).get('words') or 'not sure: see the questions'}"
                if ident.get("show_at") is not None else "no suggestion",
                ms, sm or ms, fix)
        elif " ".join(sorted(ms & (_DEFINING | tv.SECTION | {"air", "water", "elec", "chilled", "hot", "condenser"})))\
                not in pick and "weather" not in ms and not any(set(e.split()) <= ms for e in pick if len(e.split()) >= 3):
            add(pid, "point", "unknown_kind", "these tags make no kind of point Haystack 4 or the packs describe")
        q = tv._quantity_dim(ms)
        dim = tv.DIM.get(p["unit"]) if p.get("unit") else None
        if q and dim and q != dim and not (q == "pct" and dim is None):
            ds = [s for s in tagbase.data_suggestions(p, {"markers": sorted(ms)}) if s["field"] == "unit"]
            add(pid, "point", "unit_conflict", f"{p['unit']} on a {tv.plain(sorted(ms)).lower()}", ms, ms,
                suggest=_relabel(p, ds[0]) if ds else None)
        elif q and q != "pct" and not p.get("unit") and p.get("kind") == "Number":
            ds = [s for s in tagbase.data_suggestions(p, {"markers": sorted(ms)}) if s["field"] == "unit"]
            add(pid, "point", "unit_missing", "calcs that convert units refuse it", None, None,
                suggest=_relabel(p, ds[0]) if ds else None)
        ek = tagbase.effective_kind(p)
        if ek != (p.get("kind") or "Number"):
            add(pid, "point", "kind_wrong", f"stored as {p.get('kind')}, behaves as {ek}", None, None,
                [{"op": "tags", "id": p["uri"], "set": {"kind": ek, "srcKind": p.get("kind") or "Number"}}])
        if pid in dups:
            add(pid, "point", "duplicate", f"the same as {dups[pid][0]}", None, None,
                [{"op": "tags", "id": p["uri"], "set": {"duplicateOf": {"ref": pts[dups[pid][0]]["uri"]}}}])
        st = p.get("stats") or {}
        if st.get("silent_s", 0) > 2 * 86400:
            add(pid, "point", "dead", f"nothing for {st['silent_s'] / 86400:.0f} days")
        elif st.get("stuck"):
            add(pid, "point", "stuck", "the same value for most of its history")
        for m in ms:
            if m not in known and m not in _SRC and m not in ("point", "his"):
                add(pid, "point", "not_haystack", f"{m} (kept: plain markers stay valid)")
    probs.sort(key=lambda x: (-x["severity"], -sum(len(v) for v in x["blind"].values()), x["code"], str(x["dis"])))
    n_pts = sum(1 for p in pts.values() if "computed" not in p["markers"])
    conforming = n_pts - len(bad_points)
    eq_bad = {x["id"] for x in probs if x["kind"] == "equip" and x["severity"] >= 2}
    return {"problems": probs, "counts": dict(Counter(x["code"] for x in probs)),
            "conformance": {"points": n_pts, "conforming": conforming,
                            "share": round(conforming / n_pts, 3) if n_pts else None,
                            "equips": len(eqs), "equips_conforming": len(eqs) - len(eq_bad)}}


# ------------------------------------------------------------------ import report

def _source(p: dict) -> str:
    u = p["uri"][len("urn:point:"):]
    return u.split("/", 1)[0] if "/" in u else "other"


def _relabel(p: dict, s: dict) -> dict:
    """A unit suggestion for one point: what it says now, what it would say, the values it rests on, and the
    ops (the old unit kept as srcUnit). No value is converted: a relabel is right only when the values already
    are in the new unit."""
    src = p.get("unit_raw") or p.get("unit")
    return {"action": "relabel", "from": src, "to": s["value"], "values": s.get("values"), "why": s["reasons"][0],
            "ops": [{"op": "tags", "id": p["uri"], "set": {"unit": s["value"], **({"srcUnit": src} if src else {})}}]}


def import_report(app, snap: dict | None = None) -> dict:
    """Per source (the connector a point came through): what arrived and what is wrong with it, with the
    fixes on offer. A fix keeps the original (srcUnit, srcKind, the history as stored)."""
    snap = snap or tagbase.snapshot(app)
    ident = tagbase.identify(app, snap)
    by: dict[str, dict] = defaultdict(lambda: {"points": 0, "kinds": Counter(), "issues": Counter(), "fixes": [],
                                               "examples": defaultdict(list), "units": {}})
    dups = {i for g in tagbase.duplicates(snap) for i in g[1:]}
    for pid, p in snap["points"].items():
        if "computed" in p["markers"]:
            continue
        src = _source(p)
        r = by[src]
        r["points"] += 1
        r["kinds"][p.get("kind") or "?"] += 1

        def issue(code, fix=None, why=""):
            r["issues"][code] += 1  # noqa: B023 - used at once
            if len(r["examples"][code]) < 5:  # noqa: B023
                r["examples"][code].append({"id": pid, "name": p["name"], "why": why})  # noqa: B023
            if fix:
                r["fixes"].append({"code": code, "id": pid, "name": p["name"], "ops": fix, "why": why})  # noqa: B023

        if not p.get("unit") and p.get("unit_raw") and tv.unit_of(p["unit_raw"]) is None \
                and p["unit_raw"].lower() not in ("no-units", "null", "none", ""):
            issue("unit_unreadable", why=f"'{p['unit_raw']}'")
        if not [t for t in tv.tokens(p["name"]) if t in tv.LEXICON]:
            issue("cryptic_name", why="no words the lexicon knows" + (
                "; the description helps" if p.get("description") else ""))
        if pid in dups:
            issue("duplicate", why="same name and history as another point")
        for s in tagbase.data_suggestions(p, tagbase.reading(ident, pid)):
            if s["field"] == "unit":  # never a fix: a suggestion, grouped, applied only after its preview
                issue("unit_suspect", None, "; ".join(s["reasons"]))
                g = r["units"].setdefault((s.get("source_unit"), s["value"]), {
                    "from": s.get("source_unit"), "to": s["value"], "action": "relabel", "points": [], "ops": []})
                rl = _relabel(p, s)
                g["points"].append({"id": pid, "name": p["name"], "values": s.get("values"), "why": s["reasons"][0]})
                g["ops"] += rl["ops"]
            elif s["field"] == "kind":
                issue("kind_confused", [{"op": "tags", "id": p["uri"], "set": {"kind": s["value"],
                                                                                  "srcKind": p.get("kind") or "?"}}],
                      "; ".join(s["reasons"]))
            elif s["field"] == "enum":
                issue("enum_no_text", why="; ".join(s["reasons"]))
            elif s["field"] == "health":
                issue({"dead": "dead", "stuck": "stuck", "gaps": "cov_gaps"}.get(s["value"], "no_history"),
                      [{"op": "tags", "id": p["uri"], "set": {"importIssue": s["value"]}}]
                      if s["value"] in ("dead", "stuck") else None, "; ".join(s["reasons"]))
            elif s["field"] == "tz":
                issue("tz_suspect", why="; ".join(s["reasons"]))
    out = {}
    for src, r in sorted(by.items()):
        out[src] = {"points": r["points"], "kinds": dict(r["kinds"]), "issues": dict(r["issues"]),
                    "examples": {k: v for k, v in r["examples"].items()}, "fixes": r["fixes"],
                    # unit relabels, never in "fixes": by source unit and new unit, each point with its values
                    "unit_suggestions": sorted(r["units"].values(), key=lambda g: -len(g["points"]))}
    return {"sources": out}


# ------------------------------------------------------------------ export for other tools

def _xid(uri: str) -> str:
    return re.sub(r"[^A-Za-z0-9_.~-]", "-", uri.split(":", 2)[-1])


def _xval(v) -> str:
    if v is True:
        return ""
    if isinstance(v, (int, float)):
        return repr(float(v)).rstrip("0").rstrip(".") if float(v) != int(v) else str(int(v))
    if isinstance(v, str) and v.startswith("@"):
        return "@" + _xid(v[1:])
    return '"' + str(v).replace("\\", "\\\\").replace('"', '\\"') + '"'


def export_xeto(snap: dict) -> str:
    """The model as Xeto instances (ph specs), for tools that read them. Internal names never reach the UI;
    this is a file to hand on."""
    from baler import haystack_api as ha

    lines = ["// Exported by Baler: sites, equipment and points with their ph specs", ""]
    for kind, recs in (("site", snap["sites"]), ("equip", snap["equips"]), ("point", snap["points"])):
        for r in recs.values():
            ms = set(r["markers"])
            spec = tv.spec_for(ms, kind) or {"site": "ph::Site", "equip": "ph::Equip", "point": "ph::Point"}[kind]
            parts = [f'dis:{_xval(r["dis"])}'] if r.get("dis") else []
            parts += sorted(m for m in ms)
            for k in ("siteRef", "equipRef", "airRef", "unit", "kind", "tz"):
                v = r["tags"].get(k)
                if isinstance(v, str) and v.startswith("@"):
                    parts.append(f"{k}:@{_xid(ha.ref_to_uri(v))}")
                elif v is not None and v is not True:
                    parts.append(f"{k}:{_xval(v)}")
            lines.append(f"@{_xid(r['uri'])}: {spec} {{ {', '.join(parts)} }}")
        lines.append("")
    return "\n".join(lines)
