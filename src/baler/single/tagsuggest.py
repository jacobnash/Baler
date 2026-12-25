"""The tagging workbench's suggestions over HTTP (experimental): the decisions for a site, biggest first, and
what the workbench asks when it isn't sure. Installed with the engine (baler.single.tagging); without this
module the rest of the workbench (tagwork) works on the model as it is tagged.

    GET  /tagging/workbench?site=             the site's decisions: equipment families, links, point patterns,
                                              data fixes - each a batch of change operations, with reasons;
                                              below SHOW_AT, questions (kind "ask") with evidence and choices
    GET  /tagging/equip?site=&key=            one proposed or existing equip: its points and their suggestions,
                                              what the packs need and don't have (gaps), with candidates

    POST /tagging/suggestions/reject          {key}: a person turns a suggestion down (operator); it isn't offered again
    GET  /tagging/suggestions/stats           shown, accepted, edited (applied in part), rejected (admin)

`register` gives the app its engine (app.tag_engine). The node's tag_suggestions setting turns it on (off by
default, site_settings); while it is off these answer 404, as if the engine weren't installed.

A suggestion is applied only by a person, one batch at a time, through POST /tagging/apply with its key: the
change set's audit then says it came from a suggestion, at what confidence, and how much of it was applied.
Every suggestion offered is logged once (tag_suggestions), so a node keeps its own count of how many were
taken as offered, cut down, or turned down: the only precision figure from real sites.
"""

from __future__ import annotations

import hashlib
import json
import re
import time
from collections import Counter, defaultdict

from baler import haystack_api as ha
from baler.single import tagbase, tagging, tagwork
from baler.single import tagvocab as tv
from baler.single.tagwork import _site_uri, _slug, equip_ops, equip_uri, point_ops


def batches(app, site: str | None, min_conf: float | None = None) -> dict:
    """The site's decisions, biggest first: each {kind, title, reasons, confidence, count, ops, items}.
    A suggestion below `min_conf` (tagging.SHOW_AT) isn't offered: the workbench asks instead (kind "ask"):
    the evidence and the candidates, alphabetical, none chosen, each with its own ops."""
    snap, ident = tagwork.state(app, site)
    min_conf = ident.get("show_at", tagging.SHOW_AT) if min_conf is None else min_conf
    ask_eq: list[dict] = []
    groups = ident["equips"]
    fams = tagging.lookalikes(groups)
    out = []
    # 1. equipment: one decision per family of look-alikes
    seen = set()
    for f in fams:
        members = [groups[k] for k in f["members"] if groups[k]["how"] != "none"]
        todo = [g for g in members if g["type"].get("type") and (not g.get("existing") or not tagbase.existing_type(
            snap["equips"][g["existing"]]["markers"]))]
        ask_eq += [g for g in todo if g["type"]["confidence"] < min_conf]
        todo = [g for g in todo if g["type"]["confidence"] >= min_conf]
        if not todo:
            continue
        t = Counter(g["type"]["type"] for g in todo).most_common(1)[0][0]
        todo = [g for g in todo if g["type"]["type"] == t]
        ops = [op for g in todo for op in equip_ops(snap, g, t, site)]
        seen |= {g["key"] for g in todo}
        conf = round(sum(g["type"]["confidence"] for g in todo) / len(todo), 2)
        out.append({"kind": "equips", "title": f"{len(todo)} × {tv.EQUIP_WORDS_PLAIN[t]} like {todo[0]['dis']}",
                    "type": t, "confidence": conf, "count": len(todo), "reasons": todo[0]["type"]["reasons"],
                    "items": [{"key": g["key"], "dis": g["dis"], "points": len(g["points"])} for g in todo],
                    "near": f["near"][:20], "ops": ops})
    # 2. links
    rels = tagging.relationships(groups)
    by_kind = defaultdict(list)
    for r in rels:
        if min(groups[r["from"]]["type"].get("confidence") or 0, groups[r["to"]]["type"].get("confidence") or 0) \
                < min_conf:
            continue  # not before both ends are settled
        src = groups[r["from"]]
        have = snap["equips"][src["existing"]]["tags"].get(r["kind"]) if src.get("existing") else None
        if isinstance(have, str) and ha.ref_to_uri(have) == equip_uri(snap, groups[r["to"]], site):
            continue  # linked already
        by_kind[(r["kind"], r["reasons"][0].split(" ")[-1] if r["kind"] != "airRef" else
                 re.sub(r"\S*\d\S*", "#", r["reasons"][0]))].append(r)
    for (kind, _why), rs in by_kind.items():
        ops = []
        for r in rs:
            src = equip_uri(snap, groups[r["from"]], site)
            ops.append({"op": "tags", "id": src, "set": {kind: {"ref": equip_uri(snap, groups[r["to"]], site)}}})
        out.append({"kind": "links", "title": f"{len(rs)} × {kind}: {rs[0]['reasons'][0]}", "confidence":
                    rs[0]["confidence"], "count": len(rs), "reasons": [r["reasons"][0] for r in rs[:3]],
                    "items": [{"from": r["from_dis"], "to": r["to_dis"]} for r in rs], "ops": ops})
    # 3. point patterns: one decision per (code, suggestion) across the site
    pats: dict[tuple, list] = defaultdict(list)
    owner = {pid: g for g in groups.values() for pid in g["points"]}
    ask_pts: dict[str, list] = defaultdict(list)
    for pid, s in ident["points"].items():
        p = snap["points"][pid]
        if "computed" in p["markers"]:
            continue
        code = tagbase.point_code(p, owner[pid].get("raw")) if pid in owner else p["name"]
        if not s or s["confidence"] < min_conf:
            if not set(p["markers"]) & tv.FUNCTION:  # not tagged yet: ask
                ask_pts[code].append(pid)
            continue
        if not point_ops(p, s["markers"]):
            continue
        pats[(code, tuple(s["markers"]))].append(pid)
    for (code, ms), ids in sorted(pats.items(), key=lambda x: -len(x[1])):
        ss = [ident["points"][i] for i in ids]
        conf = round(sum(s["confidence"] for s in ss) / len(ss), 2)
        out.append({"kind": "points", "title": f"{len(ids)} × '{snap['points'][ids[0]]['name']}' → "
                                               f"{ss[0]['words']}", "code": code, "markers": list(ms),
                    "brick": ss[0]["brick"], "confidence": conf, "count": len(ids), "reasons": ss[0]["reasons"],
                    "alternatives": ss[0]["alternatives"],
                    "items": [{"id": i, "name": snap["points"][i]["name"], "uri": snap["points"][i]["uri"]} for i in ids],
                    "ops": [op for i in ids for op in point_ops(snap["points"][i], ms)]})
    # 4. data fixes, grouped by what they set
    fixes: dict[tuple, list] = defaultdict(list)
    for pid, p in snap["points"].items():
        for d in tagbase.data_suggestions(p, tagbase.reading(ident, pid)):
            if d["field"] in ("unit", "kind") and d["value"]:
                fixes[(d["field"], d["value"], d["reasons"][0].split(":")[0])].append((pid, d))
    for (field, value, why), items in sorted(fixes.items(), key=lambda x: -len(x[1])):
        ops = []
        for pid, _d in items:
            p = snap["points"][pid]
            keep = {"srcUnit": p.get("unit_raw") or p.get("unit")} if field == "unit" and (p.get("unit") or
                                                                                           p.get("unit_raw")) \
                else {"srcKind": p.get("kind")} if field == "kind" else {}
            ops.append({"op": "tags", "id": p["uri"], "set": {field: value, **{k: v for k, v in keep.items() if v}}})
        out.append({"kind": "data", "title": f"{len(items)} × {field} → {value}: {why}", "confidence":
                    round(sum(d["confidence"] for _p, d in items) / len(items), 2), "count": len(items),
                    "reasons": items[0][1]["reasons"],
                    "items": [{"id": i, "name": snap["points"][i]["name"], "uri": snap["points"][i]["uri"]}
                              for i, _d in items], "ops": ops})
    out += ask_equips(snap, ask_eq, site) + ask_points(snap, ident, ask_pts)
    for i, b in enumerate(out):
        b["n"] = i
    return {"site": site, "show_at": min_conf, "guard": ident.get("guard"), "batches": out, "lookalikes": [{**f, "members": len(f["members"])} for f in fams[:30]]}


def _candidate(markers, ids, snap) -> dict:
    e = next((x for x in tv.picklist() if set(x["markers"]) == set(markers)), None)
    return {"label": e["words"] if e else tv.plain(sorted(markers)), "markers": sorted(markers),
            "brick": e["brick"] if e else tv.brick_for(set(markers)),
            "ops": [op for i in ids for op in point_ops(snap["points"][i], markers)]}


def ask_points(snap: dict, ident: dict, ask: dict[str, list]) -> list[dict]:
    """Points the workbench isn't sure of, one question per point code: what is known about them (name,
    description, unit, values, why it is unsure) and the readings that came closest, alphabetical, none
    chosen. No candidate at all: the person picks from the pick list (tag by name)."""
    out = []
    for code, ids in sorted(ask.items(), key=lambda x: -len(x[1])):
        p0 = snap["points"][ids[0]]
        cands: dict[tuple, None] = {}
        doubts, conf = [], []
        for i in ids:
            s = ident["points"].get(i)
            if s:
                cands[tuple(sorted(s["markers"]))] = None
                for a in s["alternatives"][:2]:
                    cands[tuple(sorted(a["markers"]))] = None
                doubts += s.get("doubts") or []
                conf.append(s["confidence"])
        st = p0.get("stats") or {}
        evidence = [f"name: {p0['name']}"] + ([f"description: {p0['description']}"] if p0.get("description") else []) \
            + [f"unit: {p0.get('unit') or p0.get('unit_raw') or 'none'}", f"value type: {p0.get('kind')}"] \
            + ([f"values {st['p05']:.4g} to {st['p95']:.4g}"] if "p05" in st else []) \
            + ([f"states: {p0['enum']}"] if p0.get("enum") else [])
        choices = sorted((_candidate(m, ids, snap) for m in cands), key=lambda c: c["label"].lower())
        out.append({"kind": "ask", "subject": "points", "title": f"{len(ids)} × '{p0['name']}': which kind of point?",
                    "confidence": round(max(conf), 2) if conf else 0.0, "count": len(ids), "code": code,
                    "evidence": evidence, "reasons": list(dict.fromkeys(doubts))[:4] or ["no reading of its name"],
                    "choices": choices, "items": [{"id": i, "name": snap["points"][i]["name"]} for i in ids[:50]],
                    "ops": []})
    return out


def split_ops(snap: dict, g: dict, site: str | None) -> list[dict]:
    """One equip per piece of equipment the points' names name (a controller serving several), points moved."""
    pts = snap["points"]
    by: dict[str, list] = defaultdict(list)
    for i in g["points"]:
        k = tagging.equip_key({**pts[i], "device": None, "path": None})
        by[k[1] if k else ""].append(i)
    s_uri = _site_uri(snap, g, site) or "urn:site:x"
    ops = []
    for key, ids in sorted(by.items()):
        if not key:
            continue
        uri = f"urn:equip:tag/{_slug(s_uri.split(':', 2)[-1])}/{_slug(key)}"
        ops.append({"op": "equip", "id": uri, "dis": key, "site": _site_uri(snap, g, site), "tags": {}})
        ops += [{"op": "move", "id": pts[i]["uri"], "equip": uri} for i in ids]
    return ops


def ask_equips(snap: dict, ask: list[dict], site: str | None) -> list[dict]:
    out = []
    for g in ask:
        t = g["type"]
        choices = [{"label": tv.EQUIP_WORDS_PLAIN.get(k, k), "type": k, "ops": equip_ops(snap, g, k, site)}
                   for k in sorted(t.get("scores") or {}, key=lambda k: tv.EQUIP_WORDS_PLAIN.get(k, k))]
        if g.get("name_keys"):
            choices.append({"label": f"Split it into {len(g['name_keys'])} by name", "type": None,
                            "ops": split_ops(snap, g, site)})
        out.append({"kind": "ask", "subject": "equip", "title": f"{g['dis']} ({len(g['points'])} points): "
                                                                  "what kind of equipment?",
                    "confidence": t["confidence"], "count": 1, "key": g["key"],
                    "evidence": (t.get("reasons") or [])[:5], "reasons": t.get("doubts") or ["its points say little"],
                    "choices": choices, "items": [{"key": g["key"], "dis": g["dis"], "points": len(g["points"])}],
                    "ops": []})
    return out


# ------------------------------------------------------------------ the suggestion log

LOG = """CREATE TABLE IF NOT EXISTS tag_suggestions (key TEXT PRIMARY KEY, site TEXT, kind TEXT, title TEXT,
    confidence REAL, offered INTEGER NOT NULL, shown_at REAL NOT NULL, outcome TEXT, applied INTEGER, at REAL,
    who TEXT)"""
OUTCOMES = ("accepted", "edited", "rejected")


def key_of(site: str | None, kind: str, title: str, ops: list) -> str:
    """A suggestion's identity: its site, kind, title and what it changes (the same offer, the same key)."""
    raw = json.dumps([site, kind, title, sorted(json.dumps(o, sort_keys=True, default=str) for o in ops)])
    return hashlib.sha256(raw.encode()).hexdigest()[:24]


def log_shown(app, site: str | None, offers: list[dict]) -> set[str]:
    """Each offer logged the first time it is shown; returns the keys already turned down."""
    now = time.time()
    with app.pool.connection() as conn:
        conn.execute(LOG)
        for b in offers:
            conn.execute("INSERT OR IGNORE INTO tag_suggestions (key, site, kind, title, confidence, offered, shown_at) "
                         "VALUES (?, ?, ?, ?, ?, ?, ?)", (b["key"], site, b["kind"], b["title"], b.get("confidence"),
                                                           len(b["ops"]), now))
        keys = [b["key"] for b in offers]
        out: set[str] = set()
        for i in range(0, len(keys), 500):
            part = keys[i:i + 500]
            out |= {r[0] for r in conn.execute(
                f"SELECT key FROM tag_suggestions WHERE outcome = 'rejected' AND key IN ({','.join('?' * len(part))})",
                part)}
    return out


def source_of(app, key, ops: list) -> dict:
    """The audit's word on where a change set came from: which suggestion, its confidence, and whether it is
    applied as offered (every one of its operations) or in part. ValueError for a key never offered."""
    if not isinstance(key, str):
        raise TypeError("suggestion is the key of a suggestion the workbench offered")
    with app.pool.connection() as conn:
        conn.execute(LOG)
        row = conn.execute("SELECT kind, title, confidence, offered FROM tag_suggestions WHERE key = ?", (key,)).fetchone()
    if row is None:
        raise ValueError("no such suggestion: it may have changed since it was shown; reload the workbench")
    kind, title, conf, offered = row
    return {"from": "suggestion", "key": key, "kind": kind, "title": title, "confidence": conf, "offered": offered,
            "applied": len(ops), "outcome": "accepted" if len(ops) >= offered else "edited"}


def record(app, key: str, outcome: str, who: str | None, applied: int | None = None) -> None:
    with app.pool.connection() as conn:
        conn.execute(LOG)
        n = conn.execute("UPDATE tag_suggestions SET outcome = ?, applied = ?, at = ?, who = ? WHERE key = ?",
                         (outcome, applied, time.time(), who, key)).rowcount
    if not n:
        raise ValueError("no such suggestion: it may have changed since it was shown; reload the workbench")


def stats(app) -> dict:
    """The node's own count: suggestions shown, and what people did with them, overall and by kind."""
    with app.pool.connection() as conn:
        conn.execute(LOG)
        rows = conn.execute("SELECT kind, COALESCE(outcome, 'open'), COUNT(*), AVG(confidence) FROM tag_suggestions "
                            "GROUP BY 1, 2").fetchall()
    by: dict = defaultdict(lambda: {"shown": 0, "open": 0, **{o: 0 for o in OUTCOMES}})
    for kind, outcome, n, _c in rows:
        for k in (kind, "all"):
            by[k]["shown"] += n
            by[k][outcome] += n
    for d in by.values():
        decided = d["accepted"] + d["edited"] + d["rejected"]
        d["taken_as_offered"] = round(d["accepted"] / decided, 3) if decided else None
    return {"all": by["all"], "by_kind": {k: v for k, v in by.items() if k != "all"}}


# ------------------------------------------------------------------ routes

def register(app) -> None:
    from baler.single.app import require, send_json

    app.tag_engine = tagging

    def q(query, k, default=None):
        return (query.get(k) or [default])[0]

    def site_id(query):
        s = q(query, "site")
        return s.lstrip("@") if s else None

    from baler.single import access

    def outside(h, claims, site) -> bool:
        """As tagwork's: a site-limited caller works one of their sites at a time; another reads as missing."""
        sc = access.scope(app, claims)
        if access.limited(sc) and (not site or not sc.allows_site(site)):
            send_json(h, 404, {"error": "no such site" if site else "choose one of your sites (site=)"})
            return True
        return False

    def on(h, app) -> bool:
        if tagbase.engine(app) is None:
            send_json(h, 404, {"error": "the suggestion engine is off"})
            return False
        return True

    @app.route("GET", "/tagging/workbench")
    def workbench(h, app, path, query, body):
        claims = require(h, app, "viewer")
        if claims and not outside(h, claims, site_id(query)) and on(h, app):
            site = site_id(query)
            wb = batches(app, site)
            offers = [b for b in wb["batches"] if b["kind"] != "ask" and b["ops"]]
            for b in offers:
                b["key"] = key_of(site, b["kind"], b["title"], b["ops"])
            no = log_shown(app, site, offers)
            wb["batches"] = [b for b in wb["batches"] if b.get("key") not in no]
            for i, b in enumerate(wb["batches"]):
                b["n"] = i
            wb["turned_down"] = len(no)
            send_json(h, 200, wb)

    @app.route("POST", "/tagging/suggestions/reject")
    def reject(h, app, path, query, body):
        from baler.single.app import json_body

        claims = require(h, app, "operator")
        if not claims or not on(h, app):
            return
        key = (json_body(h) or {}).get("key")
        sc = access.scope(app, claims)
        if access.limited(sc):  # another site's suggestion reads as missing
            with app.pool.connection() as conn:
                conn.execute(LOG)
                row = conn.execute("SELECT site FROM tag_suggestions WHERE key = ?", (key,)).fetchone()
            if not row or not row[0] or not sc.allows_site(row[0]):
                send_json(h, 404, {"error": "no such suggestion: it may have changed since it was shown; reload the "
                                            "workbench"})
                return
        try:
            from baler.single.edit import _who

            record(app, key, "rejected", _who(app, claims))
        except ValueError as exc:
            send_json(h, 404, {"error": str(exc)})
            return
        send_json(h, 200, {"ok": True})

    @app.route("GET", "/tagging/suggestions/stats")
    def get_stats(h, app, path, query, body):
        if require(h, app, "admin"):
            send_json(h, 200, stats(app))

    app.tag_source = source_of
    app.tag_record = record

    @app.route("GET", "/tagging/equip")
    def one_equip(h, app, path, query, body):
        claims = require(h, app, "viewer")
        if not claims or outside(h, claims, site_id(query)) or not on(h, app):
            return
        snap, ident = tagwork.state(app, site_id(query))
        g = ident["equips"].get(q(query, "key") or "")
        if g is None:
            send_json(h, 404, {"error": "no such equip"})
            return
        site = site_id(query)
        pts = [{"id": i, "uri": snap["points"][i]["uri"], "name": snap["points"][i]["name"],
                "unit": snap["points"][i].get("unit"), "kind": snap["points"][i].get("kind"),
                "tags": sorted(set(snap["points"][i]["markers"]) - {"point", "his"}),
                "suggestion": ident["points"].get(i)} for i in g["points"]]
        offers = []
        for p in pts:
            s = p["suggestion"]
            if s and not s.get("withheld") and s["confidence"] >= ident["show_at"]:
                ops = point_ops(snap["points"][p["id"]], s["markers"])
                if ops:
                    p["offer"] = {"key": key_of(site, "point", f"{p['name']} → {s['words']}", ops), "ops": ops}
                    offers.append({"key": p["offer"]["key"], "kind": "point", "title": f"{p['name']} → {s['words']}",
                                   "confidence": s["confidence"], "ops": ops})
        log_shown(app, site, offers)
        read = {i: s for i in g["points"] if (s := tagbase.reading(ident, i))}  # nothing the guard withheld
        gp = [x for x in tagging.gaps(snap, {"equips": {g["key"]: g}, "points": read})]
        send_json(h, 200, {**{k: v for k, v in g.items() if k != "points"}, "points": pts, "show_at": ident["show_at"],
                           "gaps": gp[0] if gp else None})
