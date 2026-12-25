"""Generate ontology/haystack4-protos.json from the Project Haystack 4 defs (phIoT, phScience, ph):
every tag's parent defs and first doc sentence, and the point prototypes each kind of equipment has,
expanded through sub-equipment and children flattening as docHaystack's Protos chapter describes.

    python tools/haystack_protos.py <path to Project-Haystack/haystack-defs checkout> [commit]

The tagging workbench (baler.single.tagvocab) builds its plain-words pick list from this table. The defs
are AFL-3.0 (Project Haystack, Copyright (c) 2011-2022 Project-Haystack); this table is derived data, kept
with a provenance header, as tools/xeto_specs.py does for the Xeto libraries.
"""

from __future__ import annotations

import json
import re
import subprocess
import sys
from pathlib import Path

LIBS = ["ph", "phScience", "phIoT"]
_SYM = re.compile(r"\^([A-Za-z0-9_\-]+)")


def _records(text: str) -> list[dict]:
    """The defs of one trio file: {name: raw text value} per record (enough of Trio for the defs)."""
    out = []
    for chunk in re.split(r"^-{5,}\s*$", text, flags=re.MULTILINE):
        rec, key = {}, None
        for line in chunk.splitlines():
            if line.lstrip().startswith("//") and key not in ("children",):
                continue
            m = re.match(r"^([A-Za-z_][A-Za-z0-9_]*):\s?(.*)$", line)
            if m and not line.startswith(" "):
                key = m.group(1)
                rec[key] = m.group(2)
            elif m is None and re.match(r"^([A-Za-z_][A-Za-z0-9_]*)\s*$", line) and not line.startswith(" "):
                key = line.strip()
                rec[key] = ""  # a bare marker (e.g. `mandatory`)
            elif key is not None:
                rec[key] += "\n" + line
        if "def" in rec:
            out.append(rec)
    return out


def _syms(v: str) -> list[str]:
    return _SYM.findall(v or "")


def _protos(v: str) -> list[list[str]]:
    out = []
    for body in re.findall(r"\{([^{}]*)\}", re.sub(r"//[^\n]*", "", v or "")):
        markers = [t for t in re.split(r"[\s,]+", body.strip()) if t and re.fullmatch(r"[A-Za-z][A-Za-z0-9]*", t)]
        if markers:
            out.append(sorted(markers))
    return out


def _doc(v: str) -> str:
    text = " ".join(x.strip() for x in (v or "").strip().strip('"').splitlines()).strip()
    text = re.sub(r"`[^`]*::([^`]*)`", r"\1", text).replace("`", "")
    first = re.split(r"(?<=[.!?])\s", text, maxsplit=1)[0]
    return first[:240]


def load(root: Path) -> dict:
    defs = {}
    for lib in LIBS:
        for f in sorted((root / "src" / lib / "lib").glob("*.trio")):
            head = f.read_text()[:400]
            if "All Rights Reserved" in head or "Academic Free License" not in head:
                raise SystemExit(f"{f}: not under the AFL header; not used")
            for r in _records(f.read_text()):
                name = _syms(r["def"])[0]
                defs[name] = {"is": _syms(r.get("is", "")), "doc": _doc(r.get("doc", "")), "lib": lib,
                              "children": _protos(r.get("children", "")),
                              "flatten": _syms(r.get("childrenFlatten", "")), "tagOn": _syms(r.get("tagOn", ""))}
    return defs


def _supers(defs: dict, name: str, seen=None) -> set[str]:
    seen = set() if seen is None else seen
    for s in defs.get(name, {}).get("is", []):
        if s not in seen:
            seen.add(s)
            _supers(defs, s, seen)
    return seen


def implements(defs: dict, markers: set[str], name: str) -> bool:
    """Does an entity with these markers implement def `name` (a tag, a conjunct, or through a subtype)?"""
    if "-" in name:
        return all(p in markers for p in name.split("-"))
    return name in markers


def implemented(defs: dict, markers: set[str]) -> set[str]:
    """Every def the entity implements, with their supertypes."""
    out = {d for d in defs if implements(defs, markers, d)}
    for d in list(out):
        out |= _supers(defs, d)
    return out


def children(defs: dict, markers: set[str]) -> list[set[str]]:
    """The entity's child protos, each with the parent's flattened tags (every implemented def's
    childrenFlatten: the parent's own subtype of each listed def, or the def itself, goes into the child)."""
    impl = implemented(defs, markers)
    flat: set[str] = set()
    for d in impl:
        for f in defs.get(d, {}).get("flatten", []):
            if f in markers:
                flat.add(f)
            for sub in impl:
                if sub != f and f in _supers(defs, sub) and (sub in markers or "-" in sub):
                    flat |= set(sub.split("-"))
    out = []
    for d in sorted(impl):
        for proto in defs.get(d, {}).get("children", []):
            out.append(set(proto) | flat)
    return out


def points_of(defs: dict, markers: set[str], depth: int = 0) -> list[set[str]]:
    """The point protos of an equip, through its sub-equipment (ducts, pipes, fans, actuators)."""
    pts = []
    for c in children(defs, markers):
        if "point" in c:
            pts.append(c)
        elif "equip" in c and depth < 3:
            pts += points_of(defs, c, depth + 1)
    return pts


# kinds of equipment and the markers of each (what the pick list offers per kind)
EQUIPS = {"ahu": "ahu", "rtu": "rtu", "doas": "doas", "mau": "mau", "fcu": "fcu", "vav": "vav", "cav": "cav",
          "chiller": "chiller", "boiler": "hot water boiler", "steamBoiler": "steam boiler",
          "coolingTower": "coolingTower", "pump": "pump motor", "chilledWaterPump": "chilled water pump motor",
          "hotWaterPump": "hot water pump motor", "condenserWaterPump": "condenser water pump motor",
          "fan": "fan motor", "exhaustFan": "exhaust fan motor", "heatExchanger": "heatExchanger",
          "meter": "ac elec meter", "heatPump": "heatPump", "unitVent": "unitVent", "radiantEquip": "radiantEquip",
          "chilledBeam": "chilledBeam", "crac": "crac", "battery": "battery", "elecPanel": "elecPanel"}


def main(argv=None) -> int:
    argv = argv or sys.argv[1:]
    root = Path(argv[0])
    commit = argv[1] if len(argv) > 1 else subprocess.run(["git", "-C", str(root), "rev-parse", "HEAD"],
                                                          check=False, capture_output=True, text=True).stdout.strip()
    defs = load(root)
    equips = {}
    for e, words in EQUIPS.items():
        markers = set(words.split()) | {"equip"}
        seen, pts = set(), []
        for p in points_of(defs, markers):
            key = " ".join(sorted(p - {"point"}))
            if key and key not in seen and not any(":" in t for t in p):
                seen.add(key)
                pts.append(sorted(p - {"point"}))
        equips[e] = sorted(pts)
    out = {"source": {"repo": "https://github.com/Project-Haystack/haystack-defs", "commit": commit,
                      "libs": LIBS, "license": "AFL-3.0", "copyright": "Copyright (c) 2011-2022 Project-Haystack",
                      "generator": "tools/haystack_protos.py"},
           "tags": {k: {"is": v["is"], "doc": v["doc"], "lib": v["lib"]} for k, v in sorted(defs.items())},
           "equips": equips, "equipMarkers": {k: sorted(set(v.split()) | {"equip"}) for k, v in EQUIPS.items()}}
    dest = Path(__file__).resolve().parent.parent / "ontology" / "haystack4-protos.json"
    dest.write_text(json.dumps(out, indent=1, sort_keys=True, ensure_ascii=False) + "\n")
    print(f"{len(defs)} defs, {sum(len(v) for v in equips.values())} point protos over {len(equips)} equips -> {dest}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
