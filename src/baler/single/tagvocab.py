"""The tagging workbench's vocabulary: how controllers name things, what the names mean in Haystack 4 markers,
and the plain-words pick list.

- `tokens(text)`: a point or equip name split into lower-case words, with run-together abbreviations taken
  apart against the lexicon (`DischAirTemp`, `CHWST`, `SA-T-SP`, `ZnTmpSp`).
- `LEXICON`: abbreviation -> concepts. A concept is a Haystack 4 marker, or a word that needs context to
  become one (`@supply` is discharge air or leaving water, `@return` return air or entering water, `@status`
  a run sensor, `@static` duct static pressure, `@setpoint`, `@command`). General BAS practice, written from
  how integrators abbreviate (ASHRAE Guideline 36 and common vendor point lists), not from any one site.
- `unit_of(text)`: a unit as a controller spells it (`degrees-fahrenheit`, `DEG F`, `in/wc`, `no-units`)
  as Baler's unit symbol, or None.
- `picklist()`: every kind of point Haystack 4 describes (the defs' prototypes, ontology/haystack4-protos.json)
  plus the ones the rule packs use, each in plain words with its markers and the Brick class beside it.
- `brick_for(markers)`: the Brick class Baler's mapping rules give a marker set (rules/haystack_to_brick.yaml).

Markers are what gets written; the Xeto spec of a record is internal (spec_for), only for the optional
export: users never see a spec name.
"""

from __future__ import annotations

import json
import re
from functools import lru_cache

from baler._paths import data_path

# ------------------------------------------------------------------ lexicon

# Concepts: Haystack markers, or @words resolved with context (resolve()).
LEXICON: dict[str, tuple[str, ...]] = {}


def _lex(words: str, *concepts: str) -> None:
    for w in words.split():
        LEXICON[w] = tuple(concepts)


# where in the system
_lex("discharge disch dis dischg da dat_ sply", "discharge")
_lex("supply sup sa s_a", "@supply")
_lex("return ret rtn ra", "@return")
_lex("mixed mix mxd ma", "mixed", "air")
_lex("outside outdoor out osa oa ambient amb", "outside", "air")
_lex("exhaust exh ea", "exhaust", "air")
_lex("relief rlf", "exhaust", "air")
_lex("zone zn zon room rm space spc", "zone")
_lex("leaving lvg lea", "leaving")
_lex("entering ent entg", "entering")
_lex("inlet inl", "inlet")
# fluids
_lex("air", "air")
_lex("water wtr", "water")
_lex("chilled", "chilled", "water")
_lex("chw", "chilled", "water")
_lex("hw hhw", "hot", "water")
_lex("hot", "hot")
_lex("condenser cond cw", "condenser", "water")
_lex("gas ng natgas", "gas")
_lex("steam stm", "steam")
# quantities
_lex("temp tmp temperature tem t tm", "temp")
_lex("humidity hum humid rh", "humidity")
_lex("pressure press pres prs p", "pressure")
_lex("static stat", "@static")
_lex("dp dpr diffpress differential", "pressure")
_lex("flow flw fl cfm airflow af gpm", "flow")
_lex("co2", "co2")
_lex("speed spd vfd hz freq", "speed")
_lex("kw power pwr demand dmd", "elec", "power")
_lex("kwh energy consumption cons", "elec", "energy")
_lex("volts volt voltage v vac", "elec", "volt")
_lex("pf powerfactor", "elec", "pf")
_lex("amps amp current", "elec", "current")
_lex("load ld", "load")
_lex("fire firing fr burner", "fire", "rate")
_lex("rate", "rate")
# equipment parts
_lex("fan fn sf supfan", "fan")
_lex("rf", "return", "fan")
_lex("ef", "exhaust", "fan")
_lex("valve vlv vl vv", "valve")
_lex("damper dmpr dmp dpr dmper dam", "damper")
_lex("filter filt flt fltr", "filter")
_lex("pump pmp pu", "pump")
_lex("compressor comp cmp", "compressor")
_lex("reheat rht rhv", "reheat")
# functions
_lex("sensor sens snsr", "sensor")
_lex("sp stpt setpt setpoint spt sptsp set", "@setpoint")
_lex("cmd command cmnd output out_ pos position sig signal", "@command")
_lex("ss startstop start stop", "run", "cmd")
_lex("en ena enable enbl", "enable")
_lex("c", "@command")
_lex("s", "@status")
_lex("status sts st stat_ proof prf fb feedback", "@status")
_lex("run running onoff on_off", "run")
_lex("alarm alm alrm fault flt_ trip", "alarm")
# states and modes
_lex("occ occupied occupancy occ_mode occmode", "occupied")
_lex("cool clg cooling cc", "cool")
_lex("heat htg heating hc ht", "heat")
_lex("stage stg", "stage")
_lex("aux auxiliary", "aux")
# whole-word shorthands for common points
_lex("sat dat", "discharge", "air", "temp")
_lex("rat", "return", "air", "temp")
_lex("mat", "mixed", "air", "temp")
_lex("oat", "outside", "air", "temp")
_lex("zat znt zt rmt rmtmp spacetemp", "zone", "air", "temp")
_lex("dsp ssp", "discharge", "air", "pressure")
_lex("chws chwst chwsup", "leaving", "chilled", "water", "temp")
_lex("chwr chwrt chwret", "entering", "chilled", "water", "temp")
_lex("hws hwst hwsup", "leaving", "hot", "water", "temp")
_lex("hwr hwrt hwret", "entering", "hot", "water", "temp")
_lex("cws cwst", "entering", "condenser", "water", "temp")
_lex("cwr cwrt", "leaving", "condenser", "water", "temp")
_lex("ccv chwv clgv", "cool", "valve")
_lex("hcv hwv htgv", "heat", "valve")
_lex("oad oadmp", "outside", "air", "damper")
_lex("vfd_spd", "speed")

# words that mean nothing for tagging (instance words, vendor noise)
STOP = {"pt", "point", "pts", "points", "value", "val", "av", "ai", "ao", "bv", "bi", "bo", "msv", "mv", "analog", "binary", "input", "output", "object", "present", "the", "of", "and", "a", "an", "in", "ch_", "obj", "nvo", "nvi", "nci", "bldg", "building", "flr", "floor", "lvl", "level"}

# equipment words: equip type -> abbreviations (used on equip names and name prefixes)
EQUIP_WORDS: dict[str, tuple[str, ...]] = {
    "ahu": ("ahu", "ah", "airhandler", "airhandlingunit", "mau", "doas", "hrv", "erv"),
    "rtu": ("rtu", "rooftop", "ru", "pkg", "packaged"),
    "vav": ("vav", "vb", "vavbox", "tu", "terminal", "box", "pvav", "fpb", "vv"),
    "fcu": ("fcu", "fc", "fancoil", "uv", "unitvent"),
    "chiller": ("ch", "chlr", "chiller", "chl", "ch_", "wcc", "acc"),
    "boiler": ("b", "blr", "boiler", "boil", "hwb"),
    "pump": ("p", "pmp", "pump", "chwp", "hwp", "cwp", "pchwp", "schwp", "phwp", "shwp"),
    "meter": ("m", "mtr", "meter", "em", "elecmeter", "kwm", "pm", "powermeter", "main", "mains"),
    "coolingTower": ("ct", "clgtwr", "tower", "coolingtower", "twr"),
    "heatPump": ("hp", "wshp", "ashp", "heatpump", "gshp"),
    "fan": ("ef", "exhfan", "fan", "rf", "sf", "tf"),
}
# the markers that say what the equip IS, and nothing more: what it carries (chilled or hot water, elec or gas,
# exhaust or return) comes only from evidence in its name or its points (equip_evidence), never from a default
# for the type (a default put "chilled water" on every hot-water pump)
EQUIP_MARKERS = {"ahu": "ahu airHandlingEquip", "rtu": "rtu", "vav": "vav terminalUnit airTerminalUnit",
                 "fcu": "fcu terminalUnit", "chiller": "chiller", "boiler": "boiler", "pump": "pump",
                 "meter": "meter", "coolingTower": "coolingTower", "heatPump": "heatPump", "fan": "fan"}
EQUIP_WORDS_PLAIN = {"ahu": "Air handler", "rtu": "Rooftop unit", "vav": "VAV box", "fcu": "Fan coil unit",
                     "chiller": "Chiller", "boiler": "Boiler", "pump": "Pump", "meter": "Meter",
                     "coolingTower": "Cooling tower", "heatPump": "Heat pump", "fan": "Fan"}
# per type, what it may carry: (markers, any of these concepts in a name is evidence for it)
EQUIP_MEDIUM: dict[str, list[tuple[str, set[str]]]] = {
    "pump": [("chilled water", {"chilled"}), ("hot water", {"hot"}), ("condenser water", {"condenser"})],
    "boiler": [("hot water", {"hot"}), ("steam", {"steam"})],
    "meter": [("elec", {"elec"}), ("naturalGas", {"gas"})],
    "fan": [("exhaust", {"exhaust"}), ("return", {"return", "@return"})],
}
# whole equip-name words the lexicon doesn't split into their evidence
_EQUIP_NAME_CONCEPTS = {"chwp": {"chilled"}, "pchwp": {"chilled"}, "schwp": {"chilled"}, "hwp": {"hot"},
                        "phwp": {"hot"}, "shwp": {"hot"}, "cwp": {"condenser"}, "hwb": {"hot"}, "elecmeter": {"elec"}, "kwm": {"elec"}, "em": {"elec"},
                        "powermeter": {"elec"}, "exhfan": {"exhaust"}, "gasmeter": {"gas"}}

_SPLIT = re.compile(r"[A-Z]+(?=[A-Z][a-z])|[A-Z]?[a-z]+|[A-Z]+|\d+|[a-z]+")
_UNITY = {"kwh", "kw", "co2", "vfd", "dp", "rh", "pf", "hz"}


def _pieces(word: str) -> list[str]:
    """A run-together lower-case word split greedily against the lexicon (`chwst` -> chwst, `satsp` -> sat sp,
    `znt` -> znt, `dmprpos` -> dmpr pos); a piece the lexicon doesn't know is kept whole."""
    if word in LEXICON or word in STOP or word.isdigit() or len(word) <= 2:
        return [word]
    best: list[str] | None = None

    def go(i: int, acc: list[str]):
        nonlocal best
        if i == len(word):
            if best is None or len(acc) < len(best):
                best = list(acc)
            return
        for j in range(len(word), i, -1):
            piece = word[i:j]
            if piece in LEXICON and (len(piece) > 1 or j == len(word)):
                acc.append(piece)
                go(j, acc)
                acc.pop()
                if best is not None and len(best) <= len(acc) + 1:
                    return

    go(0, [])
    return best if best and len(best) <= 4 else [word]


def tokens(text: str | None) -> list[str]:
    """The words of a name, lower case, abbreviations split out; digits kept as their own tokens."""
    if not text:
        return []
    out: list[str] = []
    for chunk in re.split(r"[\s\-_./\\:,;()\[\]#|@]+", str(text)):
        if not chunk:
            continue
        low = chunk.lower()
        if low in LEXICON or low in _UNITY:
            out.append(low)
            continue
        for w in _SPLIT.findall(chunk):
            lw = w.lower()
            if lw.isdigit():
                out.append(lw)
            else:
                out.extend(_pieces(lw))
    return out


def _concepts(text: str | None) -> set[str]:
    out: set[str] = set()
    for w in re.split(r"[^a-z]+", (text or "").lower()):
        out |= _EQUIP_NAME_CONCEPTS.get(w, set())
    for t in tokens(text):
        out |= set(LEXICON.get(t, ()))
    return out


ASKED_WORDS = 8  # a search reads this many different words; a kind of point is never named in more


def asked_kind(text: str | None) -> set[str]:
    """The markers of the kind of point or equipment a person asked for in words ("room pressure": zone, pressure;
    "hot water supply temp": hot, water, leaving, temp), or none when any of the words isn't one that names a kind
    (a number, "defrost")."""
    asked = list(dict.fromkeys((text or "").split()))
    if len(asked) > ASKED_WORDS or any(len(w) > 30 for w in asked):  # no kind's name, and slow to take apart
        return set()
    # "pumps" is pump: taken apart as it stands it would be pump and s (status)
    asked = [w[:-1] if w.lower() not in LEXICON and w.lower().endswith("s") and w[:-1].lower() in LEXICON else w
             for w in asked]
    words = [w for w in tokens(" ".join(asked)) if w not in STOP]
    if not all(w in LEXICON for w in words):
        return set()
    got = {c for w in words for c in LEXICON[w]}
    # water is supplied leaving the plant and returns entering it; a condenser's the other way (cws, cwr above)
    supply, back = (("discharge", "return") if "water" not in got else
                    ("entering", "leaving") if "condenser" in got else ("leaving", "entering"))
    says = {"@supply": supply, "@return": back, "@setpoint": "sp", "@command": "cmd", "@status": "run", "@static": None}
    got = {says.get(c, c) for c in got} - {None}
    return set() if any(c.startswith("@") for c in got) else got


def equip_evidence(etype: str, name: str | None, point_names=()) -> list[str]:
    """What an equip of this type carries, from evidence only: its name first (CHWP-1, HWB-2, EF-3); failing
    that, its points' names, when they point one way only. No evidence, or evidence both ways: nothing."""
    opts = EQUIP_MEDIUM.get(etype, [])
    if not opts:
        return []

    def hits(concepts):
        return [m for m, need in opts if need & concepts]

    found = hits(_concepts(name))
    if not found:
        found = sorted({m for n in point_names for m in hits(_concepts(n))})
    return found[0].split() if len(found) == 1 else []


# ------------------------------------------------------------------ units

_UNIT_TEXT = {
    "degrees-fahrenheit": "°F", "degreesfahrenheit": "°F", "deg f": "°F", "degf": "°F", "°f": "°F", "f": "°F",
    "fahrenheit": "°F", "degrees-celsius": "°C", "deg c": "°C", "degc": "°C", "°c": "°C", "c": "°C", "celsius": "°C",
    "percent": "%", "pct": "%", "%": "%", "percent-relative-humidity": "%RH", "%rh": "%RH", "rh": "%RH",
    "inches-of-water": "inH₂O", "in wc": "inH₂O", "in/wc": "inH₂O", "inwc": "inH₂O", "in. w.c.": "inH₂O",
    "\"wc": "inH₂O", "inh2o": "inH₂O", "inh₂o": "inH₂O", "pascals": "Pa", "pa": "Pa",
    "cubic-feet-per-minute": "cfm", "cfm": "cfm", "liters-per-second": "L/s", "l/s": "L/s",
    "kilowatts": "kW", "kw": "kW", "watts": "W", "w": "W", "kilowatt-hours": "kWh", "kwh": "kWh",
    "volts": "V", "v": "V", "vac": "V", "amperes": "A", "amps": "A", "a": "A",
    "pounds-force-per-square-inch": "psi", "psi": "psi", "psig": "psi", "cubic-feet-per-hour": "ft³/h", "cfh": "ft³/h",
    "ft³/h": "ft³/h", "us-gallons-per-minute": "gal/min", "gpm": "gal/min", "hertz": "Hz", "hz": "Hz",
    "parts-per-million": "ppm", "ppm": "ppm", "power-factor": "pf", "pf": "pf", "_": None,
    "no-units": None, "null": None, "none": None, "": None, "n/a": None,
    "tons-refrigeration": "tonref", "tons": "tonref", "btus-per-hour": "BTU/h",
}
DIM = {"°F": "temp", "°C": "temp", "%": "pct", "%RH": "humidity", "inH₂O": "pressure", "Pa": "pressure",
       "psi": "pressure", "cfm": "flow", "L/s": "flow", "gal/min": "flow", "ft³/h": "flow", "kW": "power", "W": "power",
       "kWh": "energy", "V": "volt", "A": "current", "Hz": "speed", "ppm": "co2", "pf": "pf", "tonref": "power",
       "BTU/h": "power"}


def unit_of(text) -> str | None:
    """A unit as a controller spells it, as Baler's symbol; None for no unit or one it can't read."""
    if text is None:
        return None
    t = re.sub(r"°\s+", "°", str(text).strip())  # "° C" as a controller spaces it (site g)
    t = re.sub(r"/hr$", "/h", t, flags=re.IGNORECASE)  # "m3/hr": per hour
    if t.lower().startswith("obix:units/"):  # an oBIX unit name, as the spec spells it (obix:units/fahrenheit)
        t = t.split("/", 1)[1]
    key = t.lower()
    if "_" in key and key.replace("_", "-") in _UNIT_TEXT:  # cubic_feet_per_minute as cubic-feet-per-minute
        return _UNIT_TEXT[key.replace("_", "-")]
    if key in _UNIT_TEXT:
        return _UNIT_TEXT[key]
    from baler.single import units

    u = units.unit(t) or units.unit(key.replace("-", "_"))
    return u.symbol if u is not None else None


# ------------------------------------------------------------------ point kinds: what the packs use

# (markers, plain words, unit dimension, kind) - the demo's and the rule packs' own vocabulary first
def _pack_points() -> list[tuple[str, str, str | None, str]]:
    from baler.single import demo, demo_sites

    seen, out = set(), []
    for spec in (demo.AHU, demo.VAV, demo.CHILLER, demo.PUMP, demo.BOILER, demo.METER, demo_sites.RTU):
        for _s, dis, kind, unit, markers in spec:
            key = " ".join(sorted(markers.split()))
            if key not in seen:
                seen.add(key)
                out.append((key, dis, DIM.get(unit) if unit else None, kind))
    return out


QUANTITY = {"temp", "humidity", "pressure", "flow", "co2", "speed", "power", "energy", "volt", "pf", "current", "load",
            "rate"}
FUNCTION = {"sensor", "cmd", "sp"}
ONE_OF = FUNCTION | {"synthetic"}  # what a point is: exactly one of these
STATE = {"run", "enable", "occupied", "alarm"}
SECTION = {"discharge", "return", "mixed", "outside", "exhaust", "zone", "leaving", "entering", "inlet"}
PART = {"fan", "valve", "damper", "filter", "pump", "compressor", "reheat"}
_ORDER = ["zone", "outside", "mixed", "return", "exhaust", "discharge", "inlet", "leaving", "entering", "chilled", "hot",
          "condenser", "elec", "air", "water", "gas", "steam", "fan", "pump", "compressor", "filter", "reheat", "heat",
          "cool", "valve", "damper", "fire", "rate", "temp", "humidity", "pressure", "flow", "co2", "speed", "power",
          "energy", "volt", "pf", "current", "load", "occupied", "run", "enable", "alarm", "sensor", "cmd", "sp"]
_WORDS = {"temp": "temperature", "sp": "setpoint", "cmd": "command", "elec": "electric", "pf": "power factor",
          "volt": "voltage", "co2": "CO₂", "run": "run", "hvacMode": "HVAC mode", "occ": "occupied",
          "unocc": "unoccupied", "vfd": "VFD", "freq": "frequency", "dewPoint": "dew point", "fire": "firing"}


def plain(markers) -> str:
    """Markers in the order a person says them, in words: `discharge air temp sp` -> `Discharge air temperature
    setpoint`."""
    ms = list(markers)
    rank = {m: i for i, m in enumerate(_ORDER)}
    ms.sort(key=lambda m: (rank.get(m, 30), m))
    words = " ".join(_WORDS.get(m, re.sub(r"([a-z])([A-Z])", r"\1 \2", m).lower()) for m in ms)
    words = words.replace("run sensor", "run status").replace("fire rate", "firing rate")
    return words[:1].upper() + words[1:]


@lru_cache(maxsize=1)
def protos() -> dict:
    with open(data_path("ontology", "haystack4-protos.json"), encoding="utf-8") as f:
        return json.load(f)


@lru_cache(maxsize=1)
def _xeto_specs() -> dict[str, frozenset]:
    with open(data_path("ontology", "xeto-ph-specs.json"), encoding="utf-8") as f:
        return {k: frozenset(v) for k, v in json.load(f)["specs"].items()}


def spec_for(markers, entity: str = "point") -> str | None:
    """The most specific Xeto spec these markers fit (internal: the optional export only)."""
    ms = set(markers) | {entity}
    best, size = None, 0
    for name, need in _xeto_specs().items():
        if entity not in need or not need <= ms:
            continue
        if len(need) > size or (len(need) == size and best and name < best):
            best, size = name, len(need)
    return best


@lru_cache(maxsize=1)
def _brick_rules():
    from baler import mapping

    return mapping.load_rules(), mapping.load_rules(mapping.EQUIP_RULES_PATH)


def brick_for(markers, entity: str = "point") -> str | None:
    """Baler's mapping rules (most specific subset wins), as autotag uses them."""
    pts, eqs = _brick_rules()
    ms = set(markers)
    hits = [r for r in (pts if entity == "point" else eqs) if set(r["tags"]) <= ms]
    return max(hits, key=lambda r: len(r["tags"]))["brick_class"] if hits else None


def _quantity_dim(markers: set[str]) -> str | None:
    for q, d in (("temp", "temp"), ("humidity", "humidity"), ("pressure", "pressure"), ("flow", "flow"),
                 ("power", "power"), ("energy", "energy"), ("volt", "volt"), ("pf", "pf"), ("current", "current"),
                 ("co2", "co2")):
        if q in markers:
            return d
    if {"valve", "damper", "speed", "load"} & markers and "sensor" not in markers - {"speed", "load"} | {"x"}:
        return "pct"
    if {"fire", "rate"} <= markers or {"speed"} & markers or {"load"} & markers:
        return "pct"
    return None


def _kind_of(markers: set[str]) -> str:
    if markers & {"run", "enable", "occupied", "alarm"} and not markers & QUANTITY:
        return "Bool"
    if {"heat", "cmd"} == markers or {"cool", "cmd"} == markers:
        return "Bool"
    return "Number"


@lru_cache(maxsize=1)
def picklist() -> list[dict]:
    """Every point kind, once: {markers, words, brick, kind, dim, equips: [equip types it belongs to], pack,
    doc}. The rule packs' own kinds first (they're what the faults need), then Haystack 4's prototypes."""
    out: dict[str, dict] = {}
    for key, dis, dim, kind in _pack_points():
        ms = key.split()
        out[key] = {"markers": ms, "words": plain(ms), "dis": dis, "brick": brick_for(ms), "kind": kind, "dim": dim,
                    "equips": [], "pack": True}
    p = protos()
    type_of = {"ahu": "ahu", "rtu": "rtu", "doas": "ahu", "mau": "ahu", "fcu": "fcu", "vav": "vav", "cav": "vav",
               "chiller": "chiller", "boiler": "boiler", "coolingTower": "coolingTower", "pump": "pump",
               "chilledWaterPump": "pump", "hotWaterPump": "pump", "condenserWaterPump": "pump", "fan": "fan",
               "exhaustFan": "fan", "meter": "meter", "heatPump": "heatPump", "unitVent": "fcu"}
    for eq, plist in p["equips"].items():
        t = type_of.get(eq)
        for ms in plist:
            s = set(ms)
            if not s & FUNCTION:
                continue
            key = " ".join(sorted(ms))
            e = out.get(key)
            if e is None:
                e = out[key] = {"markers": sorted(ms), "words": plain(ms), "dis": None, "brick": brick_for(ms),
                                "kind": _kind_of(s), "dim": _quantity_dim(s), "equips": [], "pack": False}
            if t and t not in e["equips"]:
                e["equips"].append(t)
    from baler.single import demo, demo_sites

    for t, spec in (("ahu", demo.AHU), ("vav", demo.VAV), ("chiller", demo.CHILLER), ("pump", demo.PUMP),
                    ("boiler", demo.BOILER), ("meter", demo.METER), ("rtu", demo_sites.RTU)):
        for *_x, markers in spec:
            e = out[" ".join(sorted(markers.split()))]
            if t not in e["equips"]:
                e["equips"].append(t)
    tags = p["tags"]
    for e in out.values():
        e["doc"] = "; ".join(f"{m}: {tags[m]['doc']}" for m in e["markers"] if m in tags and tags[m]["doc"])[:400]
    return sorted(out.values(), key=lambda e: (not e["pack"], e["words"]))


def is_haystack_tag(name: str) -> bool:
    return name in protos()["tags"]
