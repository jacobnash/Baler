"""What the tagging workbench reads and checks without guessing: the model as plain dicts (`snapshot`, each
point with its history statistics, `his_stats`), the value type a point really has (`effective_kind`), a
point's code (its name with the equipment part taken off: what look-alikes share), the kind an equip is
already tagged as (`existing_type`), what the rule packs need and which of their rules can run on a set of
points (`pack_needs`, `matches`, `runnable`), what the history says about a point (`data_suggestions`: a
unit, a value type, dead, stuck, a clock that looks off) and duplicates.

The suggestion engine (baler.single.tagging, experimental) is optional: `identify(app, snap)` uses it when
the app has one (app.tag_engine) and otherwise describes the equipment as it is tagged, with no suggestions.
Nothing here writes: changes go through baler.single.tagchanges.

A point here is a plain dict (see `snapshot`): id, name, dis, path, description, unit (the record's),
unit_raw (as the source said it), kind, writable, device, site, equip (its equipRef, if any), markers (the
tags it already has), stats (history, `his_stats`).
"""

from __future__ import annotations

import json
import math
import re
from collections import Counter, defaultdict

import numpy as np

from baler.single import tagvocab as tv
from baler.single import units

# identification fields a connector brings, as tags on the point (the connectors and tagbench write them)
SRC_TAGS = ("navName", "srcPath", "srcDescription", "srcDevice", "srcDeviceId", "srcObject", "srcUnit", "srcKind",
            "srcFacets", "srcSite", "enum", "bacnetObjectType", "bacnetStateText", "bacnetDeviceName")
BOOL_TEXT = {"on", "off", "true", "false", "active", "inactive", "open", "closed", "run", "stop", "yes", "no"}

# ------------------------------------------------------------------ history statistics

def his_stats(t_ms, values, end_ms: int | None = None, tz: str | None = None) -> dict:
    """What a point's history says about it: counts, range, how it changes, gaps, and when in the day it
    peaks (local time). `values`: numbers (bools as 0/1) or text."""
    t = np.asarray(t_ms, dtype=np.int64)
    n = len(t)
    out: dict = {"n": int(n)}
    if not n:
        return out
    end = int(end_ms if end_ms is not None else t[-1])
    out["first"], out["last"] = int(t[0]), int(t[-1])
    gaps = np.diff(t) / 1000.0 if n > 1 else np.array([0.0])
    out["median_gap_s"] = float(np.median(gaps)) if n > 1 else None
    out["max_gap_s"] = float(gaps.max()) if n > 1 else None
    out["silent_s"] = (end - int(t[-1])) / 1000.0
    nums, nts, texts = [], [], []
    for ts, v in zip(t.tolist(), values):
        if isinstance(v, bool) or isinstance(v, (int, float)) and not (isinstance(v, float) and math.isnan(v)):
            nums.append(float(v))
            nts.append(ts)
        elif isinstance(v, str):
            try:
                nums.append(float(v))
                nts.append(ts)
            except ValueError:
                texts.append(v)
    if texts:
        out["texts"] = sorted(Counter(texts))[:12]
        out["text_share"] = len(texts) / n
    if nums:
        x = np.asarray(nums)
        out.update(min=float(x.min()), max=float(x.max()), mean=float(x.mean()), std=float(x.std()),
                   p05=float(np.percentile(x, 5)), p95=float(np.percentile(x, 95)))
        distinct = np.unique(x)
        out["distinct"] = len(distinct)
        out["integral"] = bool(np.all(np.abs(x - np.round(x)) < 1e-9))
        out["boolish"] = bool(set(distinct.tolist()) <= {0.0, 1.0})
        tail = x[int(len(x) * 0.3):]
        out["stuck"] = bool(len(tail) >= 20 and np.all(tail == tail[0]) and len(distinct) > 1)
        out["flat"] = bool(len(distinct) == 1 and len(x) >= 20)
        if tz and len(x) >= 96 and len(distinct) > 1:
            try:
                import pandas as pd

                hrs = pd.to_datetime(np.asarray(nts), unit="ms", utc=True).tz_convert(tz).hour
                prof = pd.Series(x).groupby(np.asarray(hrs)).mean().reindex(range(24))
                prof = prof.fillna(prof.mean())
                if prof.std() > 1e-9:
                    out["peak_hour"] = int(prof.idxmax())
                    out["day_minus_night"] = float(prof.iloc[9:17].mean() - prof.iloc[[0, 1, 2, 3, 4, 23]].mean())
            except Exception:  # noqa: BLE001,S110 - a profile is extra evidence, never required
                pass
    return out


# ------------------------------------------------------------------ reading the model

def _plain_val(v):
    import openhay as oh

    if v is oh.MARKER:
        return True
    if isinstance(v, oh.Number):
        return float(v.val)
    if isinstance(v, oh.Ref):
        return "@" + str(v.id)
    return v if isinstance(v, (str, int, float, bool)) else str(v)


def _ref_id(v) -> str | None:
    return str(v.id) if v is not None and hasattr(v, "id") else None


def _text(v) -> str | None:
    return v if isinstance(v, str) and v else None


def _states(r) -> str | None:
    """A point's state names, comma-separated: Haystack's enum, else what a BACnet device gave (Windrow's
    bacnetStateText - a list, or its JSON text - or bacnetInactiveText/bacnetActiveText)."""
    if _text(r.get("enum")):
        return r["enum"]
    st = r.get("bacnetStateText")
    if isinstance(st, str) and st.startswith("["):
        try:
            st = json.loads(st)
        except ValueError:
            pass
    if isinstance(st, (list, tuple)) and st:
        return ",".join(str(x) for x in st)
    if _text(st):
        return st
    if _text(r.get("bacnetInactiveText")) and _text(r.get("bacnetActiveText")):
        return f"{r['bacnetInactiveText']},{r['bacnetActiveText']}"
    return None


def snapshot(app, site: str | None = None, with_stats: bool = True, end_ms: int | None = None) -> dict:
    """Sites, equips and points as plain dicts, each point with its history statistics."""
    import openhay as oh

    from baler import haystack_api as ha
    from baler.single import history

    sites, equips, points = {}, {}, {}
    for r in app.backend.read_filter("site or equip or point", None):
        rid = str(r["id"].id)
        markers = sorted(k for k, v in r.items() if v is oh.MARKER)
        base = {"id": rid, "uri": ha.ref_to_uri("@" + rid), "dis": str(r.get("dis") or ""), "markers": markers,
                "tags": {k: _plain_val(v) for k, v in r.items() if k != "id"},
                "site": _ref_id(r.get("siteRef")), "tz": r.get("tz") if isinstance(r.get("tz"), str) else None}
        if "site" in r:
            sites[rid] = base
        elif "equip" in r:
            equips[rid] = base
        elif "point" in r:
            points[rid] = {**base, "equip": _ref_id(r.get("equipRef")),
                           "name": str(r.get("navName") or r.get("dis") or rid.rsplit("/", 1)[-1]),
                           "path": _text(r.get("srcPath")), "description": _text(r.get("srcDescription")),
                           "unit": str(r["unit"]) if r.get("unit") else None, "unit_raw": _text(r.get("srcUnit")),
                           "kind": str(r.get("kind") or "Number"),
                           "writable": "writable" in r or "bacnetCommandable" in r,
                           "object_type": _text(r.get("bacnetObjectType")), "enum": _states(r),
                           "device": _text(r.get("srcDevice")) or _text(r.get("bacnetDeviceName")),
                           "src_site": _text(r.get("srcSite"))}
    for eid, e in equips.items():  # an equip on no site (a Windrow device): where its points say they are
        if not e["site"]:
            e["src_site"] = Counter(p.get("src_site") for p in points.values()
                                    if p["equip"] == eid and p.get("src_site")).most_common(1)[0][0] \
                if any(p["equip"] == eid and p.get("src_site") for p in points.values()) else None
    if site:
        sdis = sites.get(site, {}).get("dis")
        alone = len(sites) == 1
        equips = {k: e for k, e in equips.items() if e["site"] == site or
                  (not e["site"] and (alone or (e.get("src_site") and e["src_site"] == sdis)))}
        points = {k: p for k, p in points.items() if p["site"] == site or p["equip"] in equips
                  or (p["site"] is None and p.get("src_site") and p["src_site"] == sdis)}
    if with_stats and points:
        with app.pool.connection() as conn:
            for p in points.values():
                ts, vals = history.read_arrays(conn, p["uri"])
                s = sites.get(p["site"] or "") or next((x for x in sites.values() if x["dis"] == p.get("src_site")),
                                                        None)
                tz = iana(s["tz"]) if s and s.get("tz") else None
                p["stats"] = his_stats(ts, vals.tolist() if hasattr(vals, "tolist") else list(vals), end_ms, tz)
    return {"sites": sites, "equips": equips, "points": points}


def iana(tz: str) -> str | None:
    try:
        import openhay as oh

        return getattr(oh.haystack_tz(tz), "key", None)
    except Exception:  # noqa: BLE001
        return None


def effective_kind(p: dict) -> str:
    """The value type a point really has: a 0/1 number or ON/OFF text is a Bool."""
    st = p.get("stats") or {}
    kind = p.get("kind") or "Number"
    if st.get("boolish") and kind != "Bool" and st.get("distinct", 0) == 2 and not p.get("unit"):
        return "Bool"
    if st.get("texts") and {x.lower() for x in st["texts"]} <= BOOL_TEXT:
        return "Bool"
    return kind


def _chunks(text: str) -> list[str]:
    return [c for c in re.split(r"[\s\-_./\\:]+", text or "") if c]


def point_code(p: dict, key: str | None) -> str:
    """The point's own part of its name (the equipment part taken off), normalised: what look-alike
    equipment shares."""
    name = p.get("name") or ""
    if p.get("path") and not p.get("device"):
        name = str(p["path"]).rsplit("/", 1)[-1]
    elif key and not p.get("device"):
        ch, kc = _chunks(name), _chunks(key)
        if [c.lower() for c in ch[: len(kc)]] == [c.lower() for c in kc]:
            name = "-".join(ch[len(kc):])
    return re.sub(r"[^a-z0-9]", "", name.lower()) or name.lower()


# markers that say what an equip is or carries (what "like" copies from its source)
EQUIP_KIND_MARKERS = {m for v in tv.EQUIP_MARKERS.values() for m in v.split()} | \
    {m for opts in tv.EQUIP_MEDIUM.values() for ms, _ in opts for m in ms.split()}


def equip_markers(snap: dict, g: dict, etype: str) -> list[str]:
    """A new or untyped equip's markers: its type's, plus what its name or points show it carries."""
    names = [snap["points"][i]["name"] for i in g.get("points", ()) if i in snap["points"]]
    return tv.EQUIP_MARKERS[etype].split() + tv.equip_evidence(etype, g.get("raw") or g.get("dis"), names)


def existing_type(markers) -> str | None:
    for t in ("rtu", "ahu", "vav", "fcu", "chiller", "boiler", "pump", "meter", "coolingTower", "heatPump", "fan"):
        if t in markers:
            return t
    return None


# ------------------------------------------------------------------ what the rule packs need

_SIB = re.compile(r"sib\('([^']+)'\)(\.fillna)?")


def pack_needs() -> dict[str, list[dict]]:
    """Per equipment kind, the pack rules that apply to it: {type: [{key, name, pack, point: filter, sibs:
    [filters its code reads with no fallback]}]}."""
    from baler.single import rule_packs

    out: dict[str, list[dict]] = defaultdict(list)
    for pack in rule_packs.PACKS:
        for r in pack["rules"]:
            flt = r["filter"]
            types = re.findall(r"equipRef->(\w+)", flt) or {
                "ahu": ["ahu"], "vav": ["vav"], "chw": ["chiller"], "hw": ["boiler"], "rtu": ["rtu"],
                "meter": ["meter"]}.get(pack["key"], [])
            sibs = sorted({f for f, fill in _SIB.findall(r["code"]) if not fill})
            base = re.sub(r"\s*and\s*\(?equipRef->\w+(\s*or\s*equipRef->\w+)*\)?", "", flt).strip()
            for t in dict.fromkeys("rtu" if t == "heatPump" else t for t in types):
                out[t].append({"key": r["key"], "name": r["name"], "pack": pack["key"], "point": base, "sibs": sibs})
    return out


def matches(markers: set[str], flt: str) -> bool:
    """A small Haystack filter evaluator over marker sets (and, or, not, parentheses; comparisons and ->
    count as true). Enough for the packs' filters, which test markers."""
    toks = re.findall(r"\(|\)|\w+==\"[^\"]*\"|\w+->\w+|\w+", flt)
    pos = 0

    def expr():
        nonlocal pos
        v = term()
        while pos < len(toks) and toks[pos] == "or":
            pos += 1
            v = term() or v
        return v

    def term():
        nonlocal pos
        v = factor()
        while pos < len(toks) and toks[pos] == "and":
            pos += 1
            v = factor() and v
        return v

    def factor():
        nonlocal pos
        t = toks[pos]
        pos += 1
        if t == "not":
            return not factor()
        if t == "(":
            v = expr()
            pos += 1
            return v
        return True if ("==" in t or "->" in t) else t in markers

    try:
        return bool(expr())
    except IndexError:
        return False


def runnable(etype: str | None, point_markers: list[set[str]]) -> dict:
    """Which pack rules can run on one equip with these points: {runnable: [keys], blocked: [{key, name,
    missing}], possible}. A rule runs when a point matches its filter and every sibling its code reads without
    a fallback exists."""
    ok, blocked = [], []
    needs = pack_needs().get(etype or "", [])
    for r in needs:
        miss = [] if any(matches(m, r["point"]) for m in point_markers) else [r["point"]]
        miss += [s for s in r["sibs"] if not any(matches(m, s) for m in point_markers)]
        if miss:
            blocked.append({"key": r["key"], "name": r["name"], "missing": miss})
        else:
            ok.append(r["key"])
    return {"runnable": ok, "blocked": blocked, "possible": len(needs)}


# ------------------------------------------------------------------ data-based suggestions

def data_suggestions(p: dict, suggestion: dict | None = None) -> list[dict]:
    """What the history says about one point: [{field, value, reasons, confidence}] - a unit, a value type,
    an enum without its states, dead or stuck, a clock that looks off."""
    st = p.get("stats") or {}
    if not st.get("n"):
        return [{"field": "health", "value": "no history", "reasons": ["no samples stored"], "confidence": 0.9}]
    out = []
    want = set((suggestion or {}).get("markers") or p.get("markers") or [])
    unit = p.get("unit") or tv.unit_of(p.get("unit_raw"))
    raw = p.get("unit_raw") or p.get("unit")
    # a multistate or enum point has states, not a unit (a 1-4 fan speed is not a percent); a unit the source
    # sent that can't be read is the source's own (m3/hr read wrong once): nothing is suggested over either
    staged = bool(st.get("integral") and st.get("distinct", 0) <= 8 and st.get("max", 99) <= 10)
    no_unit = staged or bool(p.get("enum")) or (raw and tv.unit_of(raw) is None and str(raw).strip().lower()
                                                not in ("no-units", "null", "none", "", "n/a", "_"))
    if "min" in st:
        lo, hi = st["p05"], st["p95"]
        dim = tv.DIM.get(unit) if unit else None
        # a unit the source gives that measures the same thing is never relabelled: a relabel is right only when
        # the label is wrong and the values are already in the new unit (no values are converted). °C past what
        # the point can read in °C (air over 45, water over 100: hot water runs 60-82 °C) is °F mislabelled
        hot_c = 100 if want & {"water", "steam"} else 45
        if "temp" in want and (dim != "temp" or (unit == "°C" and hi > hot_c)):
            if 40 <= lo and hi <= 120:
                out.append({"field": "unit", "value": "°F", "confidence": 0.85 if unit else 0.75, "reasons": [
                    f"a temperature whose values run {lo:.1f} to {hi:.1f}: °F, not {unit or 'no unit'}"]})
            elif -10 <= lo and hi <= 45 and dim != "temp":
                out.append({"field": "unit", "value": "°C", "confidence": 0.7,
                            "reasons": [f"a temperature whose values run {lo:.1f} to {hi:.1f}: °C"]})
        if (want & {"valve", "damper", "speed", "load"} or {"fire", "rate"} <= want) and unit != "%" \
                and "Bool" != effective_kind(p) and 0 <= lo and hi <= 100.5:
            out.append({"field": "unit", "value": "%", "confidence": 0.8,
                        "reasons": [f"a position or output, values {lo:.0f} to {hi:.0f}: percent"]})
        if {"flow", "air"} <= want and not units.compatible(unit, "cfm") and hi > 50:  # m³/h is a flow too
            out.append({"field": "unit", "value": "cfm", "confidence": 0.6 if unit else 0.7,
                        "reasons": [f"an air flow, values up to {hi:.0f}: cfm"]})
        if {"pressure", "air"} <= want and unit != "inH₂O" and 0 <= lo and hi < 5:
            out.append({"field": "unit", "value": "inH₂O", "confidence": 0.75,
                        "reasons": [f"duct pressure, values {lo:.2f} to {hi:.2f}: inches of water"]})
        if "humidity" in want and unit != "%RH" and 5 <= lo and hi <= 100:
            out.append({"field": "unit", "value": "%RH", "reasons": ["relative humidity"], "confidence": 0.8})
        if {"power", "elec"} <= want and unit != "kW":
            if unit == "W" and 5 < hi < 5000:
                out.append({"field": "unit", "value": "kW", "confidence": 0.6, "reasons": [
                    f"electric power that peaks at {hi:.0f}: kW (a building in W would read thousands)"]})
            elif not unit:
                out.append({"field": "unit", "value": "kW", "reasons": ["electric power"], "confidence": 0.6})
        if st.get("boolish") and p.get("kind") != "Bool" and st.get("distinct") == 2:
            out.append({"field": "kind", "value": "Bool", "confidence": 0.85,
                        "reasons": ["only 0 and 1 stored: an on/off value sent as a number"]})
        elif st.get("integral") and 2 <= st.get("distinct", 0) <= 8 and not p.get("enum") \
                and p.get("kind") == "Number" and not unit and not st.get("boolish"):
            out.append({"field": "enum", "value": None, "confidence": 0.65, "reasons": [
                f"{st['distinct']} whole-number states and no state names: an enum missing its text"]})
        if st.get("stuck"):
            out.append({"field": "health", "value": "stuck", "confidence": 0.8,
                        "reasons": ["the same value for the last 70% of its history after it had moved"]})
        if st.get("peak_hour") is not None and want & {"occupied", "run", "flow", "power", "damper"} \
                and st.get("day_minus_night", 0) < 0 and st["peak_hour"] in (0, 1, 2, 3, 4, 23):
            out.append({"field": "tz", "value": "check", "confidence": 0.55, "reasons": [
                f"busiest at {st['peak_hour']:02d}:00 local: a device stamping local time as UTC looks like this"]})
    if no_unit:
        out = [x for x in out if x["field"] != "unit"]
    for x in out:  # a unit is only ever a relabel (no values are converted), shown with what it rests on
        if x["field"] == "unit":
            x.update(action="relabel", source_unit=raw, values=[st["p05"], st["p95"]])
    if st.get("texts"):
        isbool = {x.lower() for x in st["texts"]} <= BOOL_TEXT
        out.append({"field": "kind", "value": "Bool" if isbool else "Str", "confidence": 0.8,
                    "reasons": [f"stored as text: {', '.join(st['texts'][:4])}"]})
    if st.get("silent_s", 0) > 2 * 86400:
        out.append({"field": "health", "value": "dead", "confidence": 0.9,
                    "reasons": [f"nothing for {st['silent_s'] / 86400:.0f} days"]})
    if st.get("median_gap_s") and st.get("max_gap_s", 0) > 12 * max(st["median_gap_s"], 60) and st["max_gap_s"] > 6 * 3600:
        out.append({"field": "health", "value": "gaps", "confidence": 0.6, "reasons": [
            (f"gaps up to {st['max_gap_s'] / 3600:.0f} h against a usual {st['median_gap_s'] / 60:.0f} min: "
            "change-of-value reporting, or a lost connection")]})
    return out


def duplicates(snap: dict) -> list[list[str]]:
    """Points that are the same object twice: the same name (a trailing _1 aside) in the same place, and the
    same history (count, mean, first and last sample)."""
    by: dict[tuple, list] = defaultdict(list)
    for pid, p in snap["points"].items():
        st = p.get("stats") or {}
        if not st.get("n"):
            continue
        name = re.sub(r"[_\-]1$", "", p.get("name") or "")
        where = (p.get("path") or "").rsplit("/", 1)[0].removesuffix("_1")
        sig = (p.get("src_site") or p.get("site"), p.get("device"), where, name, st.get("n"),
               round(st["mean"], 4) if "mean" in st else tuple(st.get("texts") or ()), st.get("first"), st.get("last"))
        by[sig].append(pid)
    return [sorted(v) for v in by.values() if len(v) > 1]


_existing_type = existing_type  # the name the engine and the bench scripts use


# ------------------------------------------------------------------ with or without the engine

def existing(snap: dict) -> dict:
    """The equipment as it is tagged, no suggestions: {equips: {key: group}, points: {}} in the shape the
    engine's identify() gives (one group per existing equip, keyed "e:<id>"), so everything that reads equips
    and their points works without the engine."""
    groups: dict[str, dict] = {}
    for eid, e in snap["equips"].items():
        t = existing_type(e["markers"])
        groups["e:" + eid] = {"key": "e:" + eid, "existing": eid, "dis": e["dis"], "how": "existing", "raw": None,
                              "points": [], "site": e["site"], "src_site": e.get("src_site"),
                              "type": {"type": t, "confidence": 1.0 if t else 0.0,
                                       "reasons": ["already tagged"] if t else [], "scores": {t: 9.0} if t else {}}}
    for pid, p in snap["points"].items():
        if p.get("equip") and "e:" + p["equip"] in groups:
            groups["e:" + p["equip"]]["points"].append(pid)
    for g in groups.values():
        g["points"].sort()
        g["codes"] = sorted({point_code(snap["points"][i], None) for i in g["points"]})
    return {"equips": groups, "points": {}, "show_at": None}


def engine(app):
    """The suggestion engine this app runs with (baler.single.tagging, set by tagsuggest.register), or None:
    also None while the node's tag_suggestions setting is off (the default), so the workbench is then the same
    as on a node without the engine."""
    eng = getattr(app, "tag_engine", None)
    if eng is None:
        return None
    from baler.single import site_settings

    return eng if site_settings.get(app, "tag_suggestions") is True else None


def reading(ident: dict, pid: str) -> dict | None:
    """The engine's reading of a point's name, for what is worked out from it (a unit from its values), or
    None when the site guard has withheld it (tagging.withhold): the names that mislead a suggestion mislead those."""
    s = ident["points"].get(pid)
    return None if s and s.get("withheld") else s


def identify(app, snap: dict) -> dict:
    """The engine's equipment and point suggestions when the app has the engine; else `existing(snap)`."""
    eng = engine(app)
    return eng.identify(snap) if eng is not None else existing(snap)
