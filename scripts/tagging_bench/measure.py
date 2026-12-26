"""Measure tagging on a raw dataset against its hidden truth: what Baler does today, and what the workbench
suggests, in numbers.

    python scripts/tagging_bench/measure.py DATASET_DIR WORK_DIR [--json OUT]

Three states of one dataset, each loaded fresh into WORK_DIR (scripts/tagging_bench/load.py):

before   (load --mode today) the records as today's connectors leave them, nothing else done:
         points tagged right / wrong / untagged; equips formed (a record holding >= 80 % of a true equip's
         points and nothing else) and typed; pack rules runnable per true equip; conformance share.
suggest  (load --mode full) the workbench's suggestions, unaccepted: point-tag accuracy (exact marker set:
         right / wrong / no suggestion), equip-type accuracy (per true equip, the type of the proposed group
         holding most of its points: right / wrong / no suggestion), and the decisions an operator needs.
accepted every batch accepted as offered, no corrections: conformance, runnable rules, points right.
after    the same data with the true tagging applied through the change-set machinery (the fully tagged
         state both routes aim at): conformance share and rules runnable per equip.

Decisions to reach the fully tagged state (the counting rules, applied the same way to both):
  workbench  one per batch accepted (a family of look-alike equips, a link kind, a point pattern, a data fix
             group) when every item in it is right; a batch with wrong items costs 1 + one per wrong item,
             unless most are wrong, when it is rejected (0) and its items are done by hand; by hand, one
             decision per distinct (point code, true tags) for points (a pattern apply), one per true equip
             not formed right, one per equip-type correction, one per missing VAV link.
  today      the record editor: an equip only exists where Windrow made one (BACnet, one per device); its
             kind is one decision per equip (Map, with a template); points are tagged by "Edit all
             matches" on dis== (one decision per distinct (name, true tags) among reachable points);
             units and kinds the same way. A point with no equip can't be put on one (equipRef isn't
             editable) and a Ref (airRef) can't be written: those are counted as unreachable, not as
             decisions.
"""

from __future__ import annotations

import argparse
import json
import shutil
import sys
from collections import Counter, defaultdict
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import load

IGNORE = {"point", "his", "writable", "cur", "equip", "computed"}


def _truth(ds: Path):
    truth = json.loads((ds / "truth.json").read_text())
    pts = [json.loads(x) for x in (ds / "points.jsonl").read_text().splitlines() if x.strip()]
    uri_key = {load.point_uri(ds.name, p): p["key"] for p in pts}
    return truth, pts, uri_key


def _app(work: Path, name: str):
    from baler.single.app import App

    d = work / name
    shutil.rmtree(d, ignore_errors=True)
    return App(d)


def _point_markers(p: dict) -> set[str]:
    from baler.single import tagcheck

    return set(p["markers"]) - IGNORE - tagcheck._SRC


def _equip_match(groups: dict, pts_of: dict, uri_key: dict, truth: dict, snap: dict) -> dict:
    """True equip -> (group key, whether the group is exactly it: >= 80 % of its points, nothing else)."""
    out = {}
    for te in truth["equips"]:
        want = {k for k, v in truth["points"].items() if v["equip"] == te and "duplicate" not in
                " ".join(v["defects"])}
        best, bestn, exact = None, 0, False
        for gk, ids in pts_of.items():
            keys = {uri_key[snap["points"][i]["uri"]] for i in ids}
            n = len(keys & want)
            if n > bestn:
                others = {k for k in keys if truth["points"][k]["equip"] not in (te,) and not
                          any(d.startswith("duplicate_of") for d in truth["points"][k]["defects"])}
                best, bestn, exact = gk, n, n >= 0.8 * len(want) and not others
        out[te] = (best, exact)
    return out


def _runnable(etype, markers_list):
    from baler.single import tagging

    return tagging.runnable(etype, markers_list)


def before(ds: Path, work: Path) -> dict:
    from baler.single import tagcheck, tagging

    truth, _pts, uri_key = _truth(ds)
    app = _app(work, "before")
    try:
        load.load(ds, app, "today")
        snap = tagging.snapshot(app)
        res = Counter()
        for pid, p in snap["points"].items():
            tm = set(truth["points"][uri_key[p["uri"]]]["markers"])
            have = _point_markers(p)
            res["untagged" if not have else "right" if have == tm else "wrong"] += 1
        pts_of = defaultdict(list)
        for pid, p in snap["points"].items():
            if p.get("equip"):
                pts_of[p["equip"]].append(pid)
        match = _equip_match({}, pts_of, uri_key, truth, snap)
        formed = sum(1 for _g, ex in match.values() if ex)
        typed = sum(1 for te, (g, ex) in match.items() if ex and tagging._existing_type(
            snap["equips"][g]["markers"]) == truth["equips"][te]["type"])
        run = poss = 0
        for te, (g, ex) in match.items():
            ceiling = _runnable(truth["equips"][te]["type"], [set(truth["points"][k]["markers"]) for k, v in
                                                              truth["points"].items() if v["equip"] == te])
            poss += len(ceiling["runnable"])
            if g and ex:
                t = tagging._existing_type(snap["equips"][g]["markers"])
                run += len(_runnable(t, [_point_markers(snap["points"][i]) for i in pts_of[g]])["runnable"])
        val = tagcheck.validate(app, snap)
        # today's decisions
        reach = [p for p in snap["points"].values() if p.get("equip")]
        unreachable = len(snap["points"]) - len(reach)
        groups = set()
        unit_groups, kind_groups = set(), set()
        for p in reach:
            t = truth["points"][uri_key[p["uri"]]]
            if _point_markers(p) != set(t["markers"]):
                groups.add((p["dis"], tuple(t["markers"])))
            if t.get("unit") and t["unit"] not in ("_",) and p.get("unit") != t["unit"]:
                unit_groups.add((p["dis"], t["unit"]))
            if t.get("kind") and p.get("kind") != t["kind"]:
                kind_groups.add((p["dis"], t["kind"]))
        equip_decisions = sum(1 for te, (g, ex) in match.items() if g and ex)
        vavs = [te for te, v in truth["equips"].items() if v.get("airRef")]
        return {"points": len(snap["points"]), "tags": dict(res), "true_equips": len(truth["equips"]),
                "equips_formed": formed, "equips_typed": typed, "rules_runnable": run, "rules_possible_truth": poss,
                "rules_per_equip": round(run / len(truth["equips"]), 2),
                "rules_per_equip_truth": round(poss / len(truth["equips"]), 2),
                "conformance": val["conformance"],
                "decisions_today": {"equip_kinds": equip_decisions, "point_tag_bulk_edits": len(groups),
                                    "unit_edits": len(unit_groups), "kind_edits": len(kind_groups),
                                    "total": equip_decisions + len(groups) + len(unit_groups) + len(kind_groups),
                                    "unreachable_points_no_equip": unreachable,
                                    "unreachable_equips": len(truth["equips"]) - equip_decisions,
                                    "unreachable_links": len(vavs)}}
    finally:
        app.close()


def suggest(ds: Path, work: Path) -> dict:
    from baler.single import tagging, tagsuggest

    truth, _pts, uri_key = _truth(ds)
    app = _app(work, "suggest")
    try:
        load.load(ds, app, "full")
        snap = tagging.snapshot(app)
        ident = tagging.identify(snap)
        key_of = {pid: uri_key[p["uri"]] for pid, p in snap["points"].items()}
        res, conf_right, conf_wrong = Counter(), [], []
        wrong_examples = Counter()
        by_defect = defaultdict(Counter)
        for pid, s in ident["points"].items():
            t = truth["points"][key_of[pid]]
            tm = set(t["markers"])
            v = "none" if not s else "right" if set(s["markers"]) == tm else "wrong"
            res[v] += 1
            for d in t["defects"] or ["clean"]:
                by_defect[d.split(":")[0]][v] += 1
            if s:
                (conf_right if v == "right" else conf_wrong).append(s["confidence"])
            if v == "wrong":
                wrong_examples[(" ".join(s["markers"]), " ".join(sorted(tm)))] += 1
        pts_of = {g["key"]: g["points"] for g in ident["equips"].values() if g["how"] != "none"}
        match = _equip_match(ident["equips"], pts_of, uri_key, truth, snap)
        eq = Counter()
        for te, (g, _ex) in match.items():
            got = ident["equips"][g]["type"].get("type") if g else None
            eq["none" if not got else "right" if got == truth["equips"][te]["type"] else "wrong"] += 1
        eq_formed = sum(1 for _g, ex in match.values() if ex)
        # decisions with the workbench
        site_ids = list(snap["sites"])
        dec = Counter()
        handled_pts, handled_eq = set(), set()
        right_group = {g: te for te, (g, ex) in match.items() if g and ex}
        for site in site_ids:
            b = tagsuggest.batches(app, site)
            for x in b["batches"]:
                if x["kind"] == "equips":
                    ok = [i for i in x["items"] if i["key"] in right_group and
                          truth["equips"][right_group[i["key"]]]["type"] == x["type"]]
                    bad = len(x["items"]) - len(ok)
                    if len(ok) >= bad:
                        dec["equip_batches"] += 1
                        dec["equip_fixes"] += bad
                        handled_eq |= {right_group[i["key"]] for i in ok}
                elif x["kind"] == "points":
                    ids = [i["id"] for i in x["items"]] if x["count"] <= 50 else None
                    ids = ids if ids is not None else [pid for pid, s in ident["points"].items() if s and
                                                       tuple(s["markers"]) == tuple(x["markers"])]
                    okk = [i for i in ids if set(truth["points"][key_of[i]]["markers"]) == set(x["markers"])]
                    if len(okk) >= len(ids) - len(okk):
                        dec["point_batches"] += 1
                        handled_pts |= set(okk)
                elif x["kind"] == "links":
                    dec["link_batches"] += 1
                elif x["kind"] == "data":
                    dec["data_batches"] += 1
        manual = set()
        for pid, p in snap["points"].items():
            t = truth["points"][key_of[pid]]
            if pid in handled_pts or (not t["markers"] and not (ident["points"].get(pid) or {}).get("markers")):
                continue
            if set(_point_markers(p)) == set(t["markers"]):
                continue
            g = next((g for g in ident["equips"].values() if pid in g["points"]), None)
            manual.add((tagging.point_code(p, (g or {}).get("raw")), tuple(sorted(t["markers"]))))
        dec["point_patterns_by_hand"] = len(manual)
        dec["equips_by_hand"] = sum(1 for te in truth["equips"] if te not in handled_eq)
        total = sum(dec.values())
        return {"points": len(snap["points"]), "suggestion": dict(res), "equip_type": dict(eq),
                "equips_formed_right": eq_formed, "by_defect": {k: dict(v) for k, v in by_defect.items()},
                "mean_conf_right": round(sum(conf_right) / max(1, len(conf_right)), 2),
                "mean_conf_wrong": round(sum(conf_wrong) / max(1, len(conf_wrong)), 2),
                "top_wrong": [[n, a, b] for (a, b), n in wrong_examples.most_common(12)],
                "decisions_workbench": {**dict(dec), "total": total}}
    finally:
        app.close()


def after(ds: Path, work: Path) -> dict:
    """The true tagging applied through change sets, then validated."""
    from baler.single import tagchanges, tagcheck, tagging, tagvocab

    truth, _pts, uri_key = _truth(ds)
    app = _app(work, "after")
    try:
        load.load(ds, app, "full")
        snap = tagging.snapshot(app, with_stats=False)
        key_uri = {v: k for k, v in uri_key.items()}
        by_uri = {p["uri"]: p for p in snap["points"].values()}
        ops = []
        site_uri = {s["dis"]: s["uri"] for s in snap["sites"].values()}
        # Windrow's equips stay where they are right; everything else goes onto an equip made for it
        for te, e in truth["equips"].items():
            uri = f"urn:equip:truth/{load._slug(te)}"
            ops.append({"op": "equip", "id": uri, "dis": e.get("dis") or te, "site": site_uri.get(e["site"]),
                        "tags": {m: True for m in e["markers"] if m != "equip"}})
        for te, e in truth["equips"].items():
            for k in ("airRef",):
                if e.get(k):
                    ops.append({"op": "tags", "id": f"urn:equip:truth/{load._slug(te)}",
                                "set": {k: {"ref": f"urn:equip:truth/{load._slug(e[k])}"}}})
        for k, t in truth["points"].items():
            uri = key_uri[k]
            if t["equip"]:
                ops.append({"op": "move", "id": uri, "equip": f"urn:equip:truth/{load._slug(t['equip'])}"})
            sets = {m: True for m in t["markers"]}
            if t.get("unit") and t["unit"] != "_":
                sets["unit"] = t["unit"]
            if t.get("kind"):
                sets["kind"] = t["kind"]
            have = _point_markers(by_uri[uri]) if uri in by_uri else set()
            drop = sorted(have - set(t["markers"]))  # what a connector's tagger got wrong goes
            if sets or drop:
                ops.append({"op": "tags", "id": uri, "set": sets, "remove": drop})
        tagchanges.apply(app, ops, "bench", "truth", recompute=False)
        now = tagging.snapshot(app, with_stats=False)
        held = {p.get("equip") for p in now["points"].values()}
        for eid, e in snap["equips"].items():  # Windrow's device equips, once empty (site-level points stay)
            if eid not in held:
                tagchanges.apply(app, [{"op": "drop", "id": e["uri"]}], "bench", "drop", recompute=False)
        snap = tagging.snapshot(app)
        ident = tagging.identify(snap)
        val = tagcheck.validate(app, snap, ident)
        run = 0
        for eid, e in snap["equips"].items():
            t = tagging._existing_type(e["markers"])
            run += len(tagging.runnable(t, [_point_markers(p) for p in snap["points"].values()
                                            if p.get("equip") == eid])["runnable"])
        del tagvocab
        return {"conformance": val["conformance"], "problems": val["counts"], "rules_runnable": run,
                "rules_per_equip": round(run / len(truth["equips"]), 2)}
    finally:
        app.close()


def accepted(ds: Path, work: Path) -> dict:
    """Every workbench batch accepted as offered, no corrections: what a hurried operator ends with."""
    from baler.single import tagchanges, tagcheck, tagging, tagsuggest

    truth, _pts, uri_key = _truth(ds)
    app = _app(work, "accepted")
    try:
        load.load(ds, app, "full")
        sites = list(tagging.snapshot(app, with_stats=False)["sites"])
        n = 0
        for kind in ("equips", "links", "points", "data"):  # equips first: links and moves name them
            for site in sites:
                for b in tagsuggest.batches(app, site)["batches"]:
                    if b["kind"] == kind and b["ops"]:
                        try:
                            tagchanges.apply(app, b["ops"], "bench", b["title"], recompute=False)
                            n += 1
                        except ValueError:
                            pass
        snap = tagging.snapshot(app)
        val = tagcheck.validate(app, snap)
        run = 0
        for eid, e in snap["equips"].items():
            t = tagging._existing_type(e["markers"])
            run += len(tagging.runnable(t, [_point_markers(p) for p in snap["points"].values()
                                            if p.get("equip") == eid])["runnable"])
        right = sum(1 for p in snap["points"].values()
                    if _point_markers(p) == set(truth["points"][uri_key[p["uri"]]]["markers"]))
        return {"batches_applied": n, "points_right": right, "conformance": val["conformance"],
                "problems": val["counts"], "rules_runnable": run,
                "rules_per_equip": round(run / len(truth["equips"]), 2)}
    finally:
        app.close()


def shown(ds: Path, work: Path) -> dict:
    """What the workbench offers at its own threshold, with the site guard: points and equip kinds shown,
    and how many of those are right (precision on what is shown); coverage is the share of points shown."""
    from baler.single import tagging

    truth, _pts, uri_key = _truth(ds)
    app = _app(work, "shown")
    try:
        load.load(ds, app, "full")
        snap = tagging.snapshot(app)
        ident = tagging.identify(snap)
        at = ident["show_at"]
        pt = {"points": 0, "shown": 0, "shown_right": 0, "hidden": 0, "hidden_right": 0, "none": 0}
        for pid, s in ident["points"].items():
            if "computed" in snap["points"][pid]["markers"]:
                continue
            pt["points"] += 1
            if not s or not s.get("markers"):
                pt["none"] += 1
                continue
            right = set(s["markers"]) == set(truth["points"][uri_key[snap["points"][pid]["uri"]]]["markers"])
            k = "shown" if s["confidence"] >= at else "hidden"
            pt[k] += 1
            pt[k + "_right"] += right
        pt["precision_shown"] = round(pt["shown_right"] / pt["shown"], 3) if pt["shown"] else None
        pt["coverage"] = round(pt["shown"] / pt["points"], 3) if pt["points"] else None
        pts_of = {g["key"]: g["points"] for g in ident["equips"].values() if g["how"] != "none"}
        eq = {"true_equips": len(truth["equips"]), "formed_right": 0, "typed_right": 0, "shown_typed": 0,
              "shown_typed_right": 0}
        for te, (g, exact) in _equip_match(ident["equips"], pts_of, uri_key, truth, snap).items():
            t = (ident["equips"][g]["type"] or {}) if g else {}
            right = t.get("type") == truth["equips"][te]["type"]
            eq["formed_right"] += bool(exact)
            eq["typed_right"] += bool(right)
            if g and t.get("type") and t.get("reasons") != ["already tagged"] and (t.get("confidence") or 0) >= at:
                eq["shown_typed"] += 1
                eq["shown_typed_right"] += bool(right)
        eq["precision_shown"] = round(eq["shown_typed_right"] / eq["shown_typed"], 3) if eq["shown_typed"] else None
        return {"show_at": at, "guard": ident.get("guard"), "points": pt, "equips": eq}
    finally:
        app.close()


def main(argv=None) -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("dataset")
    ap.add_argument("work")
    ap.add_argument("--json")
    ap.add_argument("--only", default="before,suggest,accepted,after")
    a = ap.parse_args(argv)
    ds, work = Path(a.dataset), Path(a.work)
    work.mkdir(parents=True, exist_ok=True)
    out = {"dataset": ds.name}
    for step in a.only.split(","):
        out[step] = {"before": before, "suggest": suggest, "shown": shown, "accepted": accepted, "after": after}[step](ds, work)
    text = json.dumps(out, indent=1, default=str)
    if a.json:
        Path(a.json).write_text(text)
    print(text)
    return 0


if __name__ == "__main__":
    sys.exit(main())
