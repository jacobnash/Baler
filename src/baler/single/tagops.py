"""Tagging operations a person does a site at a time, each one change set (previewed, applied, undone and audited
through tagchanges), each the same from the page and the API:

    equips_from_pattern   one name pattern with a capture, e.g. //site/bldg/fl/<vav>/ or VAV-<n>-*: every equip
                          the capture finds is made (or found, by name, on the site), and every point that
                          matches is put on its equip. Typed only from evidence (the capture's name or `type`,
                          or the captured name's prefix), with what it carries from its name and points.
    move_by_pattern       every point that matches onto one equip, or, with a capture, onto the equip the
                          capture names; equip "none" takes every point that matches off its equip.
    templates             per equip type, point name patterns to tags, saved on the node (so the next site can
                          use them) and applied to every equip of that type on a site.

A pattern: * is any text, ? one character, <name> a captured part (no /); a pattern ending in / matches what
is under it. Points are matched on their source path when they have one, else their name; case is ignored.

A captured name is refused (no equip made, its points left where they are; the preview lists it with the
reason, `refused`) when it can't name a piece of equipment:
    - it has no letter ("1", "05": a number names no equipment);
    - it is shorter than 3 characters ("B2");
    - it is a network, driver or folder name (BacnetNetwork, LonNetwork, Drivers, points, Config, Services);
    - it is a folder part shared by different folders (AHU1_PUB6438 and AHU2_PUB6438 both give PUB6438): the
      same captured text from two different folders is a controller model or type code, not one equip.
      Only a capture inside a folder of the path is checked this way; a capture in a point's own name is not.
"""

from __future__ import annotations

import fnmatch
import json
import re
import time

from baler.single import tagbase
from baler.single import tagvocab as tv

SCHEMA = """CREATE TABLE IF NOT EXISTS tagging_templates (
    name TEXT PRIMARY KEY, type TEXT NOT NULL, rows TEXT NOT NULL, who TEXT, ts REAL NOT NULL)"""

_TOKEN = re.compile(r"(<[A-Za-z_][A-Za-z0-9_]*>|\*|\?)")


class PatternError(ValueError):
    pass


MAX_STARS = 8  # `*` in one pattern (runs of * count once)
MAX_TOKENS = 200


class _Match:
    """What a GlobPattern found: the text, and each capture's span (as re.Match: group, start, end)."""

    def __init__(self, string: str, spans: dict, names: list[str]):
        self.string, self._spans, self._names = string, spans, names

    def _span(self, k):
        return self._spans[self._names[k - 1] if isinstance(k, int) else k]

    def group(self, k):
        a, b = self._span(k)
        return self.string[a:b]

    def start(self, k):
        return self._span(k)[0]

    def end(self, k):
        return self._span(k)[1]


class GlobPattern:
    """A name pattern matched without a regex: a search in the order a regex would try (* longest first, a
    capture shortest first), so the same captures, but every (token, position) that fails is remembered, so a
    point costs at most tokens x length x length steps (a regex took seconds on *a*a*a*a*a*a*a*a b: backtracking
    over every way to split the name). Case is ignored."""

    def __init__(self, toks: list[tuple], names: list[str]):
        self.toks, self.names, self.groups = toks, names, len(names)

    def fullmatch(self, text) -> _Match | None:
        text = str(text)
        low, n, toks = [c.lower() for c in text], len(text), self.toks
        failed: set[tuple[int, int]] = set()
        spans: dict[str, tuple[int, int]] = {}

        def go(ti: int, si: int) -> bool:
            if ti == len(toks):
                return si == n
            if (ti, si) in failed:
                return False
            kind, val = toks[ti]
            ok = False
            if kind == "lit":
                ok = low[si:si + len(val)] == val and go(ti + 1, si + len(val))
            elif kind == "one":  # val characters, any
                ok = si + val <= n and go(ti + 1, si + val)
            elif kind == "star":  # at least val characters, as many as can be first
                ok = any(go(ti + 1, e) for e in range(n, si + val - 1, -1))
            else:  # a capture: one or more characters but /, as few as can be first
                e = si + 1
                while e <= n and text[e - 1] != "/":
                    if go(ti + 1, e):
                        spans[val] = (si, e)
                        ok = True
                        break
                    e += 1
            if not ok:
                failed.add((ti, si))
            return ok
        return _Match(text, spans, self.names) if go(0, 0) else None


def compile_pattern(pattern: str) -> tuple[GlobPattern, list[str]]:
    """A name pattern as a GlobPattern, and the names of its captures, in order."""
    if not isinstance(pattern, str) or not pattern.strip() or len(pattern) > 500:
        raise PatternError("send a name pattern (* any text, ? one character, <name> the part that names the equip)")
    toks: list[tuple] = []
    names: list[str] = []
    for tok in _TOKEN.split(pattern.strip()):
        if not tok:
            continue
        if tok == "*":
            if not (toks and toks[-1][0] == "star"):  # ** is *
                toks.append(("star", 0))
        elif tok == "?":
            if toks and toks[-1][0] == "one":
                toks[-1] = ("one", toks[-1][1] + 1)
            else:
                toks.append(("one", 1))
        elif tok.startswith("<") and tok.endswith(">") and len(tok) > 2:
            if tok[1:-1] in names:
                raise PatternError(f"{tok} twice in the pattern")
            names.append(tok[1:-1])
            toks.append(("cap", tok[1:-1]))
        else:
            toks.append(("lit", [c.lower() for c in tok]))
    if pattern.strip().endswith("/"):
        toks.append(("star", 1))
    stars = sum(1 for k, _ in toks if k == "star")
    if stars > MAX_STARS + pattern.strip().endswith("/"):
        raise PatternError(f"at most {MAX_STARS} * in a pattern (this one has {stars}): name more of the text")
    if len(toks) > MAX_TOKENS:
        raise PatternError(f"a pattern of at most {MAX_TOKENS} parts (text, *, ?, <name>)")
    return GlobPattern(toks, names), names


def _match(rx: GlobPattern, p: dict):
    for text in (p.get("path"), p.get("name")):
        if text:
            m = rx.fullmatch(str(text))
            if m:
                return m
    return None


def type_from_name(name: str) -> str | None:
    """An equip type from the letters a name starts with (VAV-3-12 -> vav, CHWP-1 -> pump), when only one type
    uses them; one letter alone (B, P, M) is not evidence enough."""
    m = re.match(r"[A-Za-z]+", name or "")
    if not m or len(m.group()) < 2:
        return None
    w = m.group().lower()
    hits = [t for t, words in tv.EQUIP_WORDS.items() if w in words]
    return hits[0] if len(hits) == 1 else None


_FOLDER_NAME = re.compile(r"(?i)[a-z0-9]*network|drivers?|services|config|points|folders?|histories")


def refuse_reason(name: str) -> str | None:
    """Why a captured name can't name an equip (see the module doc), or None."""
    if not re.search(r"[A-Za-z]", name):
        return "no letter: a number names no equipment"
    if len(name) < 3:
        return "fewer than 3 characters"
    if _FOLDER_NAME.fullmatch(name):
        return "a network, driver or folder name, not equipment"
    return None


def _folder(m: re.Match, cap: str) -> str | None:
    """The folder a capture sits in (the text up to the end of its path segment), or None when the capture is
    in the last segment (the point's own name)."""
    end = m.string.find("/", m.end(cap))
    return m.string[:end] if end != -1 else None


def _site_equips(snap: dict, site_uri: str) -> dict[str, dict]:
    """The site's equips by lower-case name."""
    sid = next((k for k, s in snap["sites"].items() if s["uri"] == site_uri), None)
    return {str(e["dis"]).strip().lower(): e for e in snap["equips"].values() if e.get("site") == sid and e.get("dis")}


def _site(app, snap: dict, site: str | None) -> str:
    from baler.single.tagwork import _site_uri

    uri = _site_uri(snap, {}, site) if site else None
    if not uri or not any(s["uri"] == uri for s in snap["sites"].values()):
        raise PatternError("say which site (site)")
    return uri


def equips_from_pattern(app, site: str | None, pattern: str, etype: str | None = None) -> tuple[list[dict], dict]:
    from baler.single.tagwork import equip_uri, state

    rx, names = compile_pattern(pattern)
    if not names:
        raise PatternError("the pattern needs a <name> for the part that names the equip, e.g. //bldg/fl/<vav>/")
    if etype is not None and (not isinstance(etype, str) or etype not in tv.EQUIP_MARKERS):
        raise PatternError(f"type is one of {', '.join(tv.EQUIP_MARKERS)}")
    snap, _ = state(app, site)
    site_uri = _site(app, snap, site)
    sid = next(k for k, s in snap["sites"].items() if s["uri"] == site_uri)
    found: dict[str, list[str]] = {}
    shown: dict[str, str] = {}
    folders: dict[str, set] = {}
    for pid, p in snap["points"].items():
        if p.get("site") not in (sid, None):
            continue
        m = _match(rx, p)
        if m:
            v = m.group(names[0]).strip()
            found.setdefault(v.lower(), []).append(pid)
            shown.setdefault(v.lower(), v)
            folders.setdefault(v.lower(), set()).add(_folder(m, names[0]))
    refused = []
    for key in sorted(found):
        why = refuse_reason(shown[key])
        if why is None and len({f.lower() for f in folders[key] - {None}}) > 1:
            why = ("in different folders (" + ", ".join(sorted({f.rsplit("/", 1)[-1] for f in folders[key] - {None}})[:3])
                   + "): a model or type code, not one piece of equipment")
        if why:
            refused.append({"equip": shown[key], "reason": why, "points": len(found.pop(key))})
    have = _site_equips(snap, site_uri)
    ops: list[dict] = []
    made = []
    for key in sorted(found):
        dis, pids = shown[key], found[key]
        t = etype or (names[0] if names[0] in tv.EQUIP_MARKERS else None) or type_from_name(dis)
        g = {"dis": dis, "raw": dis, "points": pids}
        markers = tagbase.equip_markers(snap, g, t) if t else []
        ex = have.get(key)
        if ex is None:
            uri = equip_uri(snap, g, site)
            ex = next((e for e in snap["equips"].values() if e["uri"] == uri), None)
        if ex is None:
            ops.append({"op": "equip", "id": uri, "dis": dis, "site": site_uri, "tags": dict.fromkeys(markers, True)})
        else:
            uri = ex["uri"]
            if markers and not tagbase.existing_type(ex["markers"]):
                add = [m for m in markers if m not in ex["markers"]]
                if add:
                    ops.append({"op": "tags", "id": uri, "set": dict.fromkeys(add, True)})
        moves = [pid for pid in pids if snap["points"][pid].get("equip") != (ex or {}).get("id", "\0")]
        ops += [{"op": "move", "id": snap["points"][pid]["uri"], "equip": uri} for pid in moves]
        made.append({"equip": dis, "id": uri, "new": ex is None, "type": t, "markers": markers, "points": len(pids),
                     "moved": len(moves)})
    return ops, {"equips": made, "points": sum(len(v) for v in found.values()), "refused": refused}


def move_by_pattern(app, site: str | None, pattern: str, equip: str | None = None) -> tuple[list[dict], dict]:
    from baler.single.tagwork import state

    rx, names = compile_pattern(pattern)
    snap, _ = state(app, site)
    site_uri = _site(app, snap, site)
    sid = next(k for k, s in snap["sites"].items() if s["uri"] == site_uri)
    have = _site_equips(snap, site_uri)
    by_uri = {e["uri"]: e for e in snap["equips"].values()}
    if equip == "none":  # off their equips
        hit = [p for p in snap["points"].values() if p.get("site") in (sid, None) and _match(rx, p)]
        ops = [{"op": "unassign", "id": p["uri"]} for p in hit if p.get("equip")]
        return ops, {"points": len(hit), "moved": len(ops), "no_such_equip": []}
    if not names and (not equip or equip not in by_uri or by_uri[equip].get("site") != sid):
        raise PatternError("say which equip on this site the points go to (equip), or name it with <equip>")
    ops, unknown, matched = [], {}, 0
    for p in snap["points"].values():
        if p.get("site") not in (sid, None):
            continue
        m = _match(rx, p)
        if not m:
            continue
        matched += 1
        e = by_uri[equip] if not names else have.get(m.group(names[0]).strip().lower())
        if e is None:
            unknown.setdefault(m.group(names[0]).strip(), 0)
            unknown[m.group(names[0]).strip()] += 1
            continue
        if p.get("equip") != e["id"]:
            ops.append({"op": "move", "id": p["uri"], "equip": e["uri"]})
    return ops, {"points": matched, "moved": len(ops),
                 "no_such_equip": [{"equip": k, "points": n} for k, n in sorted(unknown.items())]}


# ------------------------------------------------------------------ templates per equip type

def ensure(app) -> None:
    with app.pool.connection() as conn:
        conn.execute(SCHEMA)


def check_template(t: dict) -> dict:
    if not isinstance(t, dict):
        raise PatternError("a template is {name, type, rows: [{match, markers}]}")
    name, etype, rows = str(t.get("name") or "").strip(), t.get("type"), t.get("rows")
    if not name or len(name) > 100:
        raise PatternError("a template needs a name (up to 100 characters)")
    if etype not in tv.EQUIP_MARKERS:
        raise PatternError(f"type is one of {', '.join(tv.EQUIP_MARKERS)}")
    if not isinstance(rows, list) or not rows or len(rows) > 300:
        raise PatternError("rows: 1 to 300 of {match, markers}")
    out = []
    for r in rows:
        if not isinstance(r, dict) or not isinstance(r.get("match"), str) or not r["match"].strip() \
                or not isinstance(r.get("markers"), list) or not r["markers"] \
                or not all(isinstance(m, str) and re.fullmatch(r"[a-z][A-Za-z0-9_]{0,60}", m) for m in r["markers"]):
            raise PatternError("each row is {match: a point name pattern, markers: [tags]}")
        from baler.single import edit

        if edit.command_tags(r["markers"]):
            raise PatternError(edit.command_refusal(", ".join(edit.command_tags(r["markers"])),
                                                    f"row {r['match'].strip()!r}: ") + ", never from a template")
        out.append({"match": r["match"].strip(), "markers": list(dict.fromkeys(r["markers"]))})
    return {"name": name, "type": etype, "rows": out}


def save_template(app, t: dict, who: str | None) -> dict:
    t = check_template(t)
    ensure(app)
    with app.pool.connection() as conn:
        conn.execute("DELETE FROM tagging_templates WHERE name = ?", (t["name"],))
        conn.execute("INSERT INTO tagging_templates (name, type, rows, who, ts) VALUES (?, ?, ?, ?, ?)",
                     (t["name"], t["type"], json.dumps(t["rows"]), who, time.time()))
    return t


def templates(app) -> list[dict]:
    ensure(app)
    with app.pool.connection() as conn:
        rows = conn.execute("SELECT name, type, rows, who, ts FROM tagging_templates ORDER BY type, name").fetchall()
    return [{"name": n, "type": t, "rows": json.loads(r), "who": w, "ts": ts} for n, t, r, w, ts in rows]


def delete_template(app, name: str) -> bool:
    ensure(app)
    with app.pool.connection() as conn:
        n = conn.execute("DELETE FROM tagging_templates WHERE name = ?", (str(name),)).rowcount
    return bool(n)


def apply_template(app, site: str | None, t: dict) -> tuple[list[dict], dict]:
    """Every equip of the template's type on the site: each of its points takes the tags of the first row whose
    pattern matches all of its whole name, or all of its code (point_code). `compared`: some of those no row matched."""
    from baler.single.tagwork import point_ops, state

    t = check_template(t)
    snap, ident = state(app, site)
    site_uri = _site(app, snap, site)
    sid = next(k for k, s in snap["sites"].items() if s["uri"] == site_uri)
    raw = {g["existing"]: g.get("raw") for g in ident["equips"].values() if g.get("existing")}
    rows = [(r["match"].lower(), r["markers"]) for r in t["rows"]]
    ops, equips, hit, miss, compared = [], 0, 0, [], []
    for eid, e in snap["equips"].items():
        if e.get("site") != sid or tagbase.existing_type(e["markers"]) != t["type"]:
            continue
        equips += 1
        for p in snap["points"].values():
            if p.get("equip") != eid:
                continue
            code = tagbase.point_code(p, raw.get(eid))
            row = next((ms for pat, ms in rows if any(fnmatch.fnmatchcase(x.lower(), pat) for x in (code, p["name"]) if x)),
                       None)
            if row is None:
                miss.append(p["name"])
                compared.append({"name": p["name"], "code": code})
                continue
            hit += 1
            ops += point_ops(p, row)
    return ops, {"equips": equips, "points_matched": hit, "points_unmatched": len(miss), "unmatched": miss[:50],
                 "compared": compared[:6]}


def site_equips(app, site: str | None) -> dict:
    """The site's equips with their points (for the page), and the points on no equip."""
    from baler.single.tagwork import state

    snap, _ = state(app, site)
    site_uri = _site(app, snap, site)
    sid = next(k for k, s in snap["sites"].items() if s["uri"] == site_uri)

    from baler.single import history

    with app.pool.connection() as conn:  # a calc output not trusted or retired says so here too (output_marks)
        marks = history.output_marks(conn, [p["uri"] for p in snap["points"].values()])

    def pt(pid, p):
        return {"id": pid, "uri": p["uri"], "name": p["name"], "path": p.get("path"),
                "markers": sorted(set(p["markers"]) - {"point", "his", "cur", "writable"}), **marks.get(p["uri"], {})}

    eqs = []
    for eid, e in sorted(snap["equips"].items(), key=lambda kv: str(kv[1].get("dis") or "")):
        if e.get("site") != sid:
            continue
        t = tagbase.existing_type(e["markers"])
        eqs.append({"id": eid, "uri": e["uri"], "dis": e.get("dis"), "type": t,
                    "likely": None if t else type_from_name(e.get("dis")),  # the kind its name says, to offer
                    "markers": sorted(set(e["markers"]) - {"equip"}),
                    "points": [pt(pid, p) for pid, p in snap["points"].items() if p.get("equip") == eid]})
    loose = [pt(pid, p) for pid, p in snap["points"].items()
             if p.get("site") in (sid, None) and not p.get("equip")]
    return {"site": site_uri, "equips": eqs, "loose": loose[:500], "loose_count": len(loose),
            "types": [{"type": k, "name": tv.EQUIP_WORDS_PLAIN[k], "markers": m.split()}
                      for k, m in tv.EQUIP_MARKERS.items()]}
