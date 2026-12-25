"""The tagging workbench's suggestion engine (experimental): from points as a connector brings them (a name, maybe a description, a
unit, a value type, a device or a path, and history) to equipment and Haystack 4 tag sets, every
suggestion with its reasons and a confidence. Nothing here writes: the changes it proposes go through
baler.single.tagchanges (preview, apply, undo, audit).

Order of work, as an integrator does it:

1. equipment first (`identify()`): loose points are grouped into pieces of equipment by device, by path
   (a parent folder) or by the equipment part of their names; each group's kind (AHU, VAV, chiller...)
   is judged from its name and from the points it holds; look-alikes are grouped ("148 units look like
   this one", `lookalikes()`), near-misses listed beside them; VAV -> AHU and plant -> AHU links proposed
   (`relationships()`);
2. points (`classify()`): each name's words, read against the lexicon (tagvocab), with the equipment's kind
   as context, its unit, value type, writability and history, snapped to a point kind of the pick list;
3. what the rule packs need and don't have (`gaps()`), per equip, with candidate points.

What needs no guess (the snapshot, the filter evaluator, which pack rules can run, what the history says
about a point, duplicates) is in baler.single.tagbase, which works without this module; the names are
re-exported here. A suggestion carries a calibrated confidence and is shown only at SHOW_AT or above.
"""

from __future__ import annotations

import re
from collections import Counter, defaultdict

from baler.single import tagvocab as tv
from baler.single.tagbase import (  # noqa: F401 - the non-guessing half, re-exported for callers of this module
    BOOL_TEXT,
    SRC_TAGS,
    _chunks,
    _existing_type,
    data_suggestions,
    duplicates,
    effective_kind,
    existing_type,
    his_stats,
    iana,
    matches,
    pack_needs,
    point_code,
    runnable,
    snapshot,
)

# identification fields a connector brings, as tags on the point (the connectors and tagbench write them)
GENERIC_FOLDERS = {"drivers", "bacnetnetwork", "points", "modbusnetwork", "network", "station", "config", "io",
                   "objects", "devices", "logic", "services", "histories", ""}




# ------------------------------------------------------------------ reading a name

def concepts(*texts) -> Counter:
    """Concept counts from the words of one or more texts (earlier texts weigh more)."""
    c: Counter = Counter()
    for weight, text in zip((1.0, 0.8, 0.6, 0.5), texts):
        for tok in tv.tokens(text):
            for con in tv.LEXICON.get(tok, ()):
                c[con] += weight
    return c


def _resolve(c: Counter, etype: str | None, writable: bool, kind: str, unit: str | None) -> tuple[set[str], list[str]]:
    """A marker set from the concepts, with the reasoning in words."""
    why: list[str] = []
    ms = {k for k, v in c.items() if v > 0 and not k.startswith("@")}
    water = bool(ms & {"water", "chilled", "hot", "condenser"})
    dim = tv.DIM.get(unit) if unit else None
    if c.get("@supply"):
        ms.add("leaving" if water else "discharge")
        why.append("'supply' read as " + ("leaving water" if water else "discharge air"))
    if c.get("@return"):
        ms.add("entering" if water else "return")
        why.append("'return' read as " + ("entering water" if water else "return air"))
    if c.get("@static") and "zone" not in ms:
        ms |= {"pressure", "discharge", "air"}
        why.append("'static' read as duct static pressure")
    if ms & {"chilled", "hot", "condenser"} and ms & {"temp", "pressure", "flow"}:
        ms.add("water")
    if not ms & tv.QUANTITY and dim in ("temp", "humidity", "pressure", "flow", "power", "energy", "volt", "co2",
                                        "current", "pf"):
        q = {"power": ("elec", "power"), "energy": ("elec", "energy"), "volt": ("elec", "volt"),
             "pf": ("elec", "pf"), "current": ("elec", "current")}.get(dim, (dim,))
        ms |= set(q)
        why.append(f"the unit ({unit}) says {' '.join(q)}")
    if "humidity" in ms and "reheat" in ms:  # rh: relative humidity or reheat
        ms.discard("reheat" if dim == "humidity" or "valve" not in ms else "humidity")
    if etype in ("vav", "fcu"):
        if "temp" in ms and not ms & (tv.SECTION - {"zone"}) and not water:
            ms.add("zone")
        if "flow" in ms and not ms & tv.SECTION:
            ms |= {"discharge", "air"}
        if "valve" in ms and not ms & {"cool", "heat", "reheat"} and etype == "vav":
            ms.add("reheat")
            why.append("a valve on a VAV read as reheat")
        if "heat" in ms and "valve" in ms and etype == "vav":
            ms.discard("heat")
            ms.add("reheat")
        if "damper" in ms:
            ms -= {"outside", "air", "discharge"}
    if etype in ("ahu", "rtu"):
        if "pressure" in ms and not ms & {"filter", "zone", "water", "building"} and not ms & tv.SECTION:
            ms |= {"discharge", "air"}
            why.append("a pressure on an air handler read as duct static")
        if "fan" in ms and not ms & tv.SECTION:
            ms |= {"discharge", "air"}
        if "filter" in ms and kind == "Number":
            ms.add("pressure")
    if etype in ("chiller", "pump", "boiler", "coolingTower") and "pressure" in ms and "air" not in ms:
        ms.add("water")
    if "fan" in ms and ms & {"discharge", "return", "exhaust"}:
        ms.add("air")
    if ms & {"discharge", "return", "mixed", "outside", "exhaust", "zone", "inlet"} and \
            ms & {"temp", "humidity", "pressure", "flow", "co2"} and not water:
        ms.add("air")
    if ms & {"power", "energy", "volt", "pf", "current"}:
        ms.add("elec")
    if c.get("@status") and not ms & {"run", "enable", "occupied", "alarm"}:
        ms.add("run")
    if "fire" in ms:
        ms.add("rate")
    if "gas" in ms and not ms & tv.QUANTITY:
        ms.add("flow")
    if "reheat" in ms and "humidity" not in ms:
        ms.add("valve")
    if "valve" in ms and "chilled" in ms:
        ms -= {"chilled", "water"}
        ms.add("cool")
    if "valve" in ms and "hot" in ms:
        ms -= {"hot", "water"}
        ms.add("heat")
    if ms & {"valve", "damper"}:
        ms -= {"temp"}
    fn = None
    if c.get("@setpoint") or "sp" in ms:
        fn = "sp"
    elif "sensor" in ms or c.get("@status"):
        fn = "sensor"
    elif c.get("@command") or "cmd" in ms:
        fn = "cmd"
    elif ms & {"valve", "damper"}:
        fn = "cmd"
        why.append("a valve or damper position read as its command")
    elif ms & {"enable"} or (ms & {"heat", "cool"} and not ms & tv.QUANTITY):
        fn = "cmd"
    elif "run" in ms:
        fn = "cmd" if writable else "sensor"
    elif ms:
        fn = "sensor"
    if etype in ("pump", "fan", "chiller", "boiler", "meter") and len(ms - {etype}) > 1:
        ms.discard(etype)  # the equipment's own marker is on the equip, not on each of its points
    ms -= {"sensor", "cmd", "sp", "stage"}
    if "occupied" in ms:
        ms = {"occupied"}
    if fn:
        ms.add(fn)
    return ms, why


_IMPORTANT = tv.QUANTITY | tv.FUNCTION | tv.STATE | {"valve", "damper", "fan", "filter", "heat", "cool", "reheat"}


def _snap(ms: set[str], etype: str | None, unit: str | None, kind: str) -> tuple[dict | None, float, list]:
    """The pick-list entry closest to a composed marker set, its score, and the runners-up."""
    if not ms or not ms & (tv.QUANTITY | tv.STATE | tv.PART | {"heat", "cool"}):
        return None, 0.0, []
    dim = tv.DIM.get(unit) if unit else None
    scored = []
    for e in tv.picklist():
        em = set(e["markers"])
        inter = len(em & ms)
        if not inter:
            continue
        s = inter / len(em | ms)
        if e["pack"]:
            s += 0.06
        if etype and etype in e["equips"]:
            s += 0.08
        elif etype and e["equips"]:
            s -= 0.05
        if dim and e["dim"]:
            s += 0.1 if dim == e["dim"] else -0.25
        if kind == e["kind"]:
            s += 0.04
        s -= 0.12 * len((em - ms) & _IMPORTANT) + 0.1 * len((ms - em) & _IMPORTANT)
        scored.append((s, e))
    if not scored:
        return None, 0.0, []
    scored.sort(key=lambda x: (-x[0], x[1]["words"]))
    return scored[0][1], scored[0][0], scored[1:4]




def classify(p: dict, etype: str | None = None) -> dict | None:
    """A point's suggested tags: {markers, words, brick, confidence (0-1), reasons, alternatives}, or None."""
    name = p.get("name") or ""
    unit = p.get("unit") or tv.unit_of(p.get("unit_raw"))
    c = concepts(name, p.get("dis") if p.get("dis") != name else None, p.get("description"))
    if not c and p.get("path"):
        c = concepts(str(p["path"]).rsplit("/", 1)[-1])
    kind = effective_kind(p)
    ms, reasons = _resolve(c, etype, bool(p.get("writable")), kind, unit)
    if not ms & (tv.QUANTITY | tv.STATE | tv.PART | {"heat", "cool"}):
        guess = _guess_from_data(p.get("stats") or {}, kind, etype)
        if guess:
            ms = (ms - {"sensor", "cmd", "sp"}) | guess[0]
            ms.add("sp" if c.get("@setpoint") else "sensor")
            reasons.append(guess[1])
    e, score, alts = _snap(ms, etype, unit, kind)
    if e is None:
        return None
    words = [t for t in tv.tokens(name) if t in tv.LEXICON]
    if words:
        reasons.insert(0, "name words: " + ", ".join(dict.fromkeys(words)))
    elif p.get("description") and concepts(p["description"]):
        reasons.insert(0, "the description: " + str(p["description"])[:60])
    if unit:
        reasons.append(f"unit {unit}")
    if etype:
        reasons.append(f"on {tv.EQUIP_WORDS_PLAIN.get(etype, etype).lower()}")
    margin = score - (alts[0][0] if alts else 0.0)
    conf = 0.35 + 0.45 * score + 0.6 * margin
    if not c:
        conf *= 0.6
    if set(e["markers"]) == ms:
        conf += 0.1
    return {"markers": e["markers"], "words": e["words"], "brick": e["brick"],
            "confidence": round(max(0.05, min(0.99, conf)), 2), "reasons": reasons, "composed": sorted(ms),
            "alternatives": [{"markers": a["markers"], "words": a["words"]} for _s, a in alts]}


def _guess_from_data(stats: dict, kind: str, etype: str | None):
    """A quantity from the values alone, when nothing in the name says it."""
    if not stats.get("n") or "min" not in stats:
        return None
    if kind == "Bool":
        if etype in ("vav", "fcu"):
            return {"occupied"}, "on/off values on a zone unit: likely occupancy"
        return {"run"}, "on/off values: likely a run status"
    lo, hi = stats["p05"], stats["p95"]
    if 35 <= lo and hi <= 110 and stats.get("std", 0) > 0.2:
        return {"temp"} | ({"zone", "air"} if etype in ("vav", "fcu") else set()), \
            f"values {lo:.0f} to {hi:.0f}: a temperature in the °F range"
    return None


# ------------------------------------------------------------------ equipment



def _is_equip_word(chunk: str) -> bool:
    lead = re.match(r"[a-z]+", chunk.lower())
    return bool(lead) and any(lead.group(0) in w for w in tv.EQUIP_WORDS.values())


def equip_key(p: dict) -> tuple[str, str] | None:
    """(how, key): the piece of equipment a loose point probably belongs to - its device, its parent folder,
    or the equipment part of its name; None when nothing says."""
    if p.get("device"):
        return "device", str(p["device"])
    if p.get("path"):
        parent = [s for s in str(p["path"]).split("/") if s][:-1]
        while parent and parent[-1].lower().replace("_", "") in GENERIC_FOLDERS:
            parent = parent[:-1]
        if any(s.lower().replace("_", "") not in GENERIC_FOLDERS for s in parent):
            return "path", "/".join(parent)
    ch = _chunks(p.get("name") or "")
    last = None
    for i, c in enumerate(ch[:-1]):
        if any(x.isdigit() for x in c) or (_is_equip_word(c) and i + 1 < len(ch) - 1 and ch[i + 1].isdigit()):
            last = i
    if last is None:
        return None
    while last + 1 < len(ch) - 1 and ch[last + 1].isdigit():  # VAV-1-03: the numbers stay with the word
        last += 1
    return "name", "-".join(ch[: last + 1])


def _equip_dis(how: str, key: str) -> str:
    return key.rsplit("/", 1)[-1].replace("_", "-") if how == "path" else key




_TYPE_EVIDENCE = {  # equip type -> [(markers a point has, weight)]
    "ahu": [({"mixed", "air", "temp"}, 2.0), ({"outside", "damper"}, 2.0), ({"discharge", "air", "pressure"}, 1.5),
            ({"cool", "valve"}, 1.0), ({"heat", "valve"}, 1.0), ({"filter"}, 1.5), ({"return", "air", "temp"}, 1.0),
            ({"discharge", "air", "fan"}, 1.0), ({"discharge", "air", "temp"}, 0.5)],
    "rtu": [({"heat", "cmd"}, 1.2), ({"cool", "cmd"}, 1.2), ({"zone", "air", "temp"}, 0.6),
            ({"discharge", "air", "temp"}, 0.6), ({"fan", "run"}, 0.6), ({"compressor"}, 1.5)],
    "vav": [({"damper", "cmd"}, 1.5), ({"discharge", "air", "flow"}, 1.5), ({"zone", "air", "temp"}, 1.0),
            ({"reheat"}, 1.0), ({"occupied"}, 0.3)],
    "fcu": [({"zone", "air", "temp"}, 0.6), ({"fan", "speed"}, 0.5), ({"valve", "cmd"}, 0.5)],
    "chiller": [({"chilled", "water", "temp"}, 2.5), ({"condenser", "water"}, 1.5), ({"load"}, 1.0)],
    "boiler": [({"hot", "water", "temp"}, 2.5), ({"fire"}, 2.0), ({"gas"}, 1.5)],
    "pump": [({"water", "pressure"}, 1.5), ({"speed"}, 1.0), ({"run", "sensor"}, 0.4)],
    "meter": [({"elec", "energy"}, 2.0), ({"elec", "volt"}, 2.0), ({"elec", "pf"}, 2.0), ({"elec", "power"}, 0.5)],
    "coolingTower": [({"condenser", "water", "temp"}, 1.5), ({"fan", "speed"}, 0.7)],
}


def equip_type(name: str, point_markers: list[set[str]]) -> dict:
    """{type, confidence, reasons, scores}: the kind of equipment, from its name and its points."""
    scores: dict[str, float] = defaultdict(float)
    reasons: dict[str, list[str]] = defaultdict(list)
    for tok in tv.tokens(name):
        for t, words in tv.EQUIP_WORDS.items():
            if tok in words:
                scores[t] += 1.0 if len(tok) == 1 else 3.0
                reasons[t].append(f"its name says {tv.EQUIP_WORDS_PLAIN[t].lower()} ({tok})")
    for t, ev in _TYPE_EVIDENCE.items():
        for need, w in ev:
            n = sum(1 for m in point_markers if need <= m)
            if n:
                scores[t] += w * min(n, 2) / 1.5
                reasons[t].append(f"has {tv.plain(sorted(need)).lower()}")
    if not scores:
        return {"type": None, "confidence": 0.0, "reasons": [], "scores": {}}
    ranked = sorted(scores.items(), key=lambda x: -x[1])
    best, s1 = ranked[0]
    s2 = ranked[1][1] if len(ranked) > 1 else 0.0
    conf = max(0.05, min(0.99, 0.3 + 0.1 * s1 + 0.25 * (s1 - s2)))
    return {"type": best, "confidence": round(conf, 2), "reasons": reasons[best][:6],
            "scores": {k: round(v, 2) for k, v in ranked[:4]}}


def equips(snap: dict) -> dict:
    """Equipment from the model: existing equips with their points, and loose points grouped into proposed
    equips. Each: {key, dis, existing (equip id or None), how, raw, points: [ids], codes, site, src_site}."""
    pts = snap["points"]
    groups: dict[str, dict] = {}
    for eid, e in snap["equips"].items():
        groups["e:" + eid] = {"key": "e:" + eid, "existing": eid, "dis": e["dis"], "how": "existing", "raw": None,
                              "points": [], "site": e["site"], "src_site": e.get("src_site")}
    for pid, p in pts.items():
        if p.get("equip") and "e:" + p["equip"] in groups:
            groups["e:" + p["equip"]]["points"].append(pid)
            continue
        where = p.get("src_site") or p.get("site") or ""
        k = equip_key(p)
        how, key = k if k else ("none", "")
        gk = f"{how}:{where}:{key}"
        g = groups.setdefault(gk, {"key": gk, "existing": None, "how": how, "raw": key or None, "points": [],
                                   "dis": _equip_dis(how, key) if k else "(no equipment found)",
                                   "site": p.get("site"), "src_site": p.get("src_site")})
        g["points"].append(pid)
    for g in groups.values():
        g["points"].sort()
        if g["existing"] and g["points"]:  # where its points sit in the source: what links are inferred from
            (k, n), = Counter(equip_key(pts[i]) for i in g["points"]).most_common(1)
            if k and n >= 0.8 * len(g["points"]):
                g["raw_how"], g["raw"] = k
        g["codes"] = sorted({point_code(pts[i], g["raw"]) for i in g["points"]})
    return groups




def identify(snap: dict) -> dict:
    """Equipment and point suggestions together, in two passes: points without context, the equips' kinds
    from those, then the points again with their equip's kind. {equips: {key: group}, points: {id:
    suggestion}}."""
    groups = equips(snap)
    pts = snap["points"]
    first = {pid: classify(p) for pid, p in pts.items()}
    for g in groups.values():
        have = _existing_type(snap["equips"][g["existing"]]["markers"]) if g["existing"] else None
        if have:
            g["type"] = {"type": have, "confidence": 1.0, "reasons": ["already tagged"], "scores": {have: 9.0}}
        elif g["how"] == "none":
            g["type"] = {"type": None, "confidence": 0.0, "reasons": ["no device, folder or name prefix"], "scores": {}}
        else:
            pm = [set((first.get(i) or {}).get("markers") or []) | set(pts[i]["markers"]) for i in g["points"]]
            g["type"] = equip_type(g["dis"] + " " + (g.get("raw") or ""), pm)
    _rescue_types(groups)
    cov = {pid: name_coverage(p) for pid, p in pts.items()}
    for g in groups.values():
        doubt_equip(g, pts, cov)
    owner = {pid: g for g in groups.values() for pid in g["points"]}
    out = {pid: classify(p, owner[pid]["type"].get("type") if pid in owner else None) for pid, p in pts.items()}
    for pid, s in out.items():
        if s:
            doubt_point(s, pts[pid], cov[pid], owner.get(pid))
    guard = withhold(snap, groups, out, cov)
    return {"equips": groups, "points": out, "show_at": SHOW_AT, "guard": guard}


# ------------------------------------------------------------------ knowing when it doesn't know
#
# The scores above say how well a reading fits the words it found; they don't say whether the words were
# understood. Three checks bring the confidence down where the evidence is thin, each with its reason:
# how much of the name the vocabulary knows, whether the unit fits the quantity, and how sure the
# equipment around the point is. A suggestion is shown only at SHOW_AT or above (chosen on the bench data,
# docs in tagwork.batches); below it the workbench asks instead, with the evidence and the candidates.

SHOW_AT = 0.7


# ------------------------------------------------------------------ the site guard
#
# On a site whose names the vocabulary mostly can't read, a point's confidence still rests on the few words
# it did read, and those mislead: French V3V read as volts, Circ as circulating water (held-back site g,
# Dec 22: 1 of 29 shown suggestions right). The guard looks at the site as a whole and, when it trips,
# offers nothing: every suggestion becomes a question. Two checks, both bars set on bench sites a-d only:
#   words known    the mean share of a point's name words the vocabulary knows (name_coverage).
#                  a-c (English) 0.91 / 0.84 / 0.89; d (German) 0.36. Bar 0.60.
#   language       the share of points whose name, display name or description has a letter outside
#                  English (é, ü, å, ß, ...) or a function word of another language (der, und, pour, och,
#                  ...; nine languages, three letters or more, none that is also a point abbreviation).
#                  a-c 0.00; d 0.07. Bar 0.05: thin, the words-known check carries d on its own.

GUARD_KNOWN = 0.6
GUARD_FOREIGN = 0.05
_ACCENT = re.compile(r"[à-öù-ÿßœæ]", re.IGNORECASE)  # not ø/Ø: also the diameter sign
# none is also an English point word (aux: auxiliary) or the start of a US place name (Los Angeles, Las Vegas,
# Des Moines)
_FOREIGN = frozenset(["der", "die", "das", "und", "oder", "für", "fuer", "mit", "von", "vom", "zum", "zur", "auf", "aus", "bei", "nach", "vor", "ein", "eine", "nicht", "ist", "les", "pour", "avec", "sous", "une", "para", "sin", "por", "una", "della", "dei", "gli", "het", "een", "voor", "naar", "uit", "bij", "niet", "och", "eller", "för", "från", "ett", "inte", "vid", "fra", "ikke", "ved", "dos", "sem", "uma"])
_LETTERS = re.compile(r"[^\W\d_]+")


def foreign(p: dict) -> bool:
    """Whether a point's name or description shows a language other than English (a letter or a function
    word). Not its display name: a connector may put the site's name there."""
    text = " ".join(str(p.get(k) or "") for k in ("name", "description"))
    return bool(_ACCENT.search(text)) or any(w in _FOREIGN for w in _LETTERS.findall(text.lower()))


def site_guard(pts: dict, cov: dict) -> dict:
    """{ok, known, foreign, why}: whether the site's names are read well enough to suggest anything."""
    if not pts:
        return {"ok": True, "known": None, "foreign": None, "why": []}
    known = round(sum(cov.values()) / len(cov), 2)
    other = round(sum(1 for p in pts.values() if foreign(p)) / len(pts), 2)
    why = []
    if known < GUARD_KNOWN:
        why.append(f"only {round(100 * known)}% of this site's name words are in the vocabulary "
                   f"(suggestions need {round(100 * GUARD_KNOWN)}%)")
    if other >= GUARD_FOREIGN:
        why.append(f"{round(100 * other)}% of its points have words or letters of a language other than English, "
                   "and the vocabulary is English only")
    return {"ok": not why, "known": known, "foreign": other, "why": why}


def _site_of(snap: dict, p: dict):
    """The site a point is judged with: its own, its equip's, or the site its source names."""
    if p.get("site"):
        return p["site"]
    e = snap["equips"].get(p.get("equip")) or {}
    return e.get("site") or p.get("src_site") or e.get("src_site")


def withhold(snap: dict, groups: dict, out: dict, cov: dict) -> dict:
    """The guard, site by site: on a site it trips, every point suggestion and equipment kind is withheld
    (confidence 0, "withheld", the reason first among its doubts), so nothing anywhere is offered from it.
    Computed points aren't judged. Returns the guard of the one site in the snapshot, or with several, {ok:
    all of them ok, sites: {site: guard}, why}."""
    by: dict = defaultdict(dict)
    for pid, p in snap["points"].items():
        if "computed" not in p["markers"]:
            by[_site_of(snap, p)][pid] = p
    guards = {s: site_guard(ps, {i: cov[i] for i in ps}) for s, ps in by.items()}
    off = {pid: guards[s] for s, ps in by.items() if not guards[s]["ok"] for pid in ps}
    for pid, gd in off.items():
        s = out.get(pid)
        if s:
            s.update(confidence=0.0, withheld=True, doubts=["suggestions are off for this site: " + "; ".join(gd["why"]),
                                                            *s.get("doubts", [])])
    for g in groups.values():
        t = g.get("type") or {}
        if t.get("type") and t.get("reasons") != ["already tagged"] and g["points"] and \
                sum(1 for i in g["points"] if i in off) * 2 > len(g["points"]):
            g["type"] = {**t, "confidence": 0.0, "withheld": True,
                         "doubts": ["suggestions are off for this site", *t.get("doubts", [])]}
    if len(guards) <= 1:
        return next(iter(guards.values()), site_guard({}, {}))
    bad = [s for s, gd in guards.items() if not gd["ok"]]
    return {"ok": not bad, "sites": guards, "why": [f"suggestions are off on {len(bad)} of {len(guards)} sites"] if bad else []}


def name_coverage(p: dict) -> float:
    """The share of a point's name words (and, if better, its description's) the vocabulary knows. Digits,
    one-letter pieces and filler words are left out of the count; nothing to count is 0."""
    def share(text):
        words = [t for t in tv.tokens(text) if len(t) > 1 and not t.isdigit() and t not in tv.STOP]
        if not words:
            return 0.0
        known = sum(1 for t in words if t in tv.LEXICON or any(t in w for w in tv.EQUIP_WORDS.values()))
        return known / len(words)
    return max(share(p.get("name")), share(p.get("description")) if p.get("description") else 0.0)


def _name_keys(g: dict, pts: dict) -> Counter:
    """The equipment the names of a device group's points name (the name prefix, as if no device were known)."""
    keys: Counter = Counter()
    for i in g["points"]:
        k = equip_key({**pts[i], "device": None, "path": None})
        if k:
            keys[k[1]] += 1
    return keys


def doubt_equip(g: dict, pts: dict, cov: dict) -> None:
    t = g.get("type") or {}
    if not t.get("type") or t.get("reasons") == ["already tagged"]:
        return
    conf, why = t["confidence"], []
    if g["how"] in ("device", "existing"):
        keys = {k for k, n in _name_keys(g, pts).items() if n >= 2}
        if len(keys) >= 2:
            conf = min(conf, 0.35)
            g["name_keys"] = sorted(keys)
            why.append(f"its points' names name {len(keys)} different pieces of equipment "
                       f"({', '.join(sorted(keys)[:4])}{'…' if len(keys) > 4 else ''}): one controller may serve several")
    if g["points"]:
        c = sum(cov[i] for i in g["points"]) / len(g["points"])
        if c < 0.6:
            why.append(f"only {round(100 * c)}% of its points' name words are known")
        conf *= 0.6 + 0.4 * c
    g["type"] = {**t, "confidence": round(conf, 2), "doubts": why}


def doubt_point(s: dict, p: dict, cov: float, g: dict | None) -> None:
    conf, why = s["confidence"], []
    if cov < 1:
        why.append(f"{round(100 * cov)}% of its name words are known")
    conf *= 0.5 + 0.5 * cov
    q = tv._quantity_dim(set(s["markers"]))
    unit = p.get("unit") or tv.unit_of(p.get("unit_raw"))
    u = tv.DIM.get(unit) if unit else None
    if q and u and q != u and not (q == "pct" and u == "speed"):
        conf *= 0.4
        why.append(f"its unit {unit} doesn't fit a {q} reading")
    ec = ((g or {}).get("type") or {}).get("confidence")
    if g is None or g["how"] == "none" or not ec:
        conf *= 0.7
        why.append("no equipment around it to go by")
    else:
        conf *= 0.6 + 0.4 * min(1.0, ec / 0.9)
        if ec < SHOW_AT:
            why.append(f"its equipment's kind is uncertain ({round(100 * ec)}%)")
    s["score"] = s["confidence"]  # how well the reading fits the words found
    s["confidence"] = round(max(0.01, min(0.99, conf)), 2)
    s["doubts"] = why


def _rescue_types(groups) -> None:
    """A group whose kind disagrees with most of its look-alikes (same point codes) takes theirs."""
    by_sig: dict[tuple, list] = defaultdict(list)
    for g in groups.values():
        if g["how"] not in ("none", "existing") and g["codes"]:
            by_sig[tuple(g["codes"])].append(g)
    for gs in by_sig.values():
        votes = Counter(g["type"]["type"] for g in gs if g["type"].get("type"))
        if not votes:
            continue
        best, n = votes.most_common(1)[0]
        if n >= max(2, len(gs) * 0.6):
            for g in gs:
                if g["type"].get("type") != best:
                    g["type"] = {**g["type"], "type": best, "confidence": round(min(0.9, n / len(gs)), 2),
                                 "reasons": g["type"].get("reasons", []) + [f"{n} of {len(gs)} look-alikes are this kind"]}


def lookalikes(groups: dict, threshold: float = 0.6) -> list[dict]:
    """Equipment that looks alike (the same point codes): [{codes, members, type, near: [{key, similarity,
    missing, extra}]}], biggest family first. A near-miss shares most codes with a family but not all."""
    by_sig: dict[tuple, list] = defaultdict(list)
    for g in groups.values():
        if g["how"] != "none" and g["codes"]:
            by_sig[tuple(g["codes"])].append(g["key"])
    fams = []
    for sig, keys in by_sig.items():
        types = Counter(groups[k].get("type", {}).get("type") for k in keys)
        fams.append({"codes": list(sig), "members": sorted(keys), "type": types.most_common(1)[0][0], "near": []})
    fams.sort(key=lambda f: (-len(f["members"]), f["codes"]))
    for f in fams:
        s = set(f["codes"])
        for o in fams:
            if o is f or len(o["members"]) > len(f["members"]):
                continue
            t = set(o["codes"])
            sim = len(s & t) / len(s | t)
            if threshold <= sim < 1.0:
                f["near"] += [{"key": k, "similarity": round(sim, 2), "missing": sorted(s - t), "extra": sorted(t - s)}
                              for k in o["members"]]
    return fams


def _nums(text: str) -> list[int]:
    return [int(x) for x in re.findall(r"\d+", text or "")]


def relationships(groups: dict) -> list[dict]:
    """Proposed links, each with its reasons and a confidence: a VAV (or fan coil) to the air handler that
    feeds it (airRef), and an air handler to the plant serving it (chilledWaterRef, hotWaterRef)."""
    out = []
    by_site: dict[str, list] = defaultdict(list)
    for g in groups.values():
        by_site[g.get("site") or g.get("src_site") or ""].append(g)
    for gs in by_site.values():
        ahus = [g for g in gs if g["type"].get("type") in ("ahu", "rtu")]
        for t in (g for g in gs if g["type"].get("type") in ("vav", "fcu")):
            best, why, conf = None, [], 0.0
            traw = t.get("raw") or t["dis"]
            for a in ahus:
                if (t.get("raw_how") or t["how"]) == (a.get("raw_how") or a["how"]) == "path" \
                        and traw.startswith((a.get("raw") or "") + "/"):
                    best, why, conf = a, [f"{t['dis']} sits under {a['dis']} in the source's tree"], 0.9
                    break
            if best is None:
                tn = _nums(t["dis"])
                hits = [a for a in ahus if tn and len(tn) >= 2 and _nums(a["dis"])[-1:] == tn[:1]]
                if len(hits) == 1:
                    best, why, conf = hits[0], [f"{t['dis']}'s first number is {hits[0]['dis']}'s number"], 0.7
            if best is None and len(ahus) == 1:
                best, why, conf = ahus[0], ["the only air handler on the site"], 0.5
            if best is not None:
                out.append({"kind": "airRef", "from": t["key"], "to": best["key"], "from_dis": t["dis"],
                            "to_dis": best["dis"], "reasons": why, "confidence": conf})
        for kind, ref in (("chiller", "chilledWaterRef"), ("boiler", "hotWaterRef")):
            plants = [g for g in gs if g["type"].get("type") == kind]
            if len(plants) == 1:
                for a in ahus:
                    out.append({"kind": ref, "from": a["key"], "to": plants[0]["key"], "from_dis": a["dis"],
                                "to_dis": plants[0]["dis"], "confidence": 0.4,
                                "reasons": [f"the site's only {kind}"]})
    return out



def gaps(snap: dict, ident: dict) -> list[dict]:
    """Per equip of a known kind: the points its pack rules need that it lacks as tagged now, each with
    candidate points from the equip ranked by how well their suggestion fits."""
    pts = snap["points"]
    out = []
    for g in ident["equips"].values():
        et = g["type"].get("type")
        if not et:
            continue
        r = runnable(et, [set(pts[i]["markers"]) for i in g["points"]])
        needs = []
        for b in r["blocked"]:
            for f in b["missing"]:
                cands = sorted(({"id": i, "name": pts[i]["name"], "words": s["words"], "confidence": s["confidence"]}
                                for i in g["points"] if (s := ident["points"].get(i))
                                and matches(set(s["markers"]), f) and not matches(set(pts[i]["markers"]), f)),
                               key=lambda c: -c["confidence"])
                needs.append({"rule": b["key"], "rule_name": b["name"], "need": f, "candidates": cands[:5],
                              "words": tv.plain([w for w in re.findall(r"\w+", f) if w not in ("and", "or", "not")])})
        out.append({"equip": g["key"], "dis": g["dis"], "type": et, "runnable": r["runnable"],
                    "possible": r["possible"], "needs": needs})
    return out


