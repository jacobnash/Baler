"""Tagging a site from tables a person fills in outside Baler (a spreadsheet), each import one change set:
previewed (with what it can't apply, and why), applied, undone and audited through tagchanges.

    refs_from_table   a two-column table, equip and its parent (CSV, tab-separated as pasted from a spreadsheet,
                      or ;), and the ref tag to set (ahuRef, or any other *Ref but siteRef/equipRef/spaceRef):
                      every equip gets the tag pointing at its parent. Names are matched on the site's equips,
                      case ignored; a name that is no equip on the site (or two of them) is reported, never
                      guessed. An empty parent takes the ref away. A first row naming no equip at all is a header
                      when it reads as one (a cell holds equip, parent, name, child or the tag name);
                      otherwise its names are reported as unknown.

    export_csv        the site's equips and points as one CSV grid, a row each:
    import_csv            type      equip or point
                          id        the record's id (keep it); an equip row with no id is a new equip
                          name      the equip's or point's name: only read (a change is reported), except a
                                    new equip's
                          equip     a point's equip, by name on this site (or @id, for an equip with no name or a
                                    name two equips share); empty: on no equip
                          markers   the record's marker tags, space-separated (an equip's without `equip`, a
                                    point's without point his cur writable)
                          unit      a point's unit; empty: no unit (tagchanges: none from its history either)
                          kind      a point's kind: Number, Bool or Str
                          path      where the point came from (only read)
                          values    the record's value tags (capacities, design flows, set points...) as one
                                    JSON object, each as the edit API takes it: a number, {"val": n, "unit": u}
                                    or text; a tag left out is removed, an empty cell removes them all. Tags
                                    the other columns carry, refs, tz (the site's), the connector's src*
                                    and those from links or live history (curVal, hisEnd...) aren't in it
                          location, manufacturer, model, serialNumber
                                    an equip's own facts as text (where it is, its make, model and serial
                                    number; findings and repair links show them); empty: not recorded. On a
                                    point: refused
                          *Ref      one column per ref tag (airRef, ahuRef...; add a column to set a new one): for
                                    an equip, the name of the equip it refers to on this site; empty: none
                      A cell starting with = + - @ ' or a tab is written with a ' in front (a spreadsheet
                      won't run it as a formula); one leading ' is taken off every cell on import. A row cut
                      short (cells missing at its end) leaves those columns as they are.
                      The edited file comes back as the differences only, one change set. A column it doesn't
                      know and a value it can't take (a unit outside the Haystack units, a kind, a bad tag, an
                      equip name not on the site, an id not on the site) are reported with their row and not
                      applied; the rest of the file is. Every row not imported at all is named in
                      not_imported (row, type, name, why), and summary says so in one line per reason:
                      nothing is dropped without being named. A file exported from another site is
                      refused that way: its rows name records that aren't on this one.
"""

from __future__ import annotations

import csv
import io
import json
import re
from collections import defaultdict

from baler.single import tagops
from baler.single import tagvocab as tv

REF_TAG = re.compile(r"[a-z][A-Za-z0-9_]*Ref")
STRUCTURAL_REFS = {"siteRef", "equipRef", "spaceRef"}
MARKER = re.compile(r"[a-z][A-Za-z0-9_]{0,60}")
# a unit's own facts (#532): text tags on the equip, each its own column, shown on its findings and repair links
UNIT_FACTS = {"location": "Location", "manufacturer": "Make", "model": "Model", "serialNumber": "Serial number"}
COLS = ["type", "id", "name", "equip", "markers", "unit", "kind", "path", "values", *UNIT_FACTS]
POINT_HIDDEN = {"point", "his", "cur", "writable"}
KINDS = ("Number", "Bool", "Str")
NOT_MARKERS = {"id", "dis", "kind", "unit", "tz", "navName", "curVal", "curStatus", "writeVal", "mod", "enum",
               "hisStart", "hisEnd", "minVal", "maxVal", "precision", "limitLow", "limitHigh", "limitSource",
               *UNIT_FACTS}  # value tags, never markers
# not in the values cell: what the other columns carry, what comes from links or live history, the site's tz,
# and the connector's own tags (src*: where it read the point)
NOT_VALUES = {"id", "dis", "navName", "navId", "unit", "kind", "tz", "mod", "curVal", "curStatus", "curErr",
              "writeVal", "writeLevel", "his", "hisStart", "hisEnd", "brickClass", "brickHasPart", "brickFeeds",
              *UNIT_FACTS}
# what a record is: markers, never values, and never from a file's values cell
STRUCTURE = {"site", "equip", "point", "space", "cur", "writable", "his"}
MAX_VALUE = 1000  # characters in one text value from a file: longer text belongs in a document
# the Haystack kinds a values cell may carry: numbers (with units) and text
_VALUE_KINDS = {"number", "int", "str", "xstr", "uri", "coord"}


def _value_tags_used(app, vals: dict) -> set[str]:
    """The tags this install's records carry as values now (`vals`), and the values an audited tagging change took
    away, as its own undo data recorded them (a file that brings back a capacity removed by mistake still works).
    Never what a change only set somewhere, nor what an undo took away (what the undone change had set): one change set's value can't make a tag a file may set everywhere.
    (value_tag_ok: never a Haystack marker either way.)"""
    from baler.store import HAYSTACK

    used = {t for v in vals.values() for t in v}
    ns = "<" + str(HAYSTACK)
    with app.pool.connection() as conn:  # the removed triples' predicates, read in SQLite (no JSON in Python)
        rows = conn.execute(
            "SELECT DISTINCT json_extract(r.value, '$[1]') FROM tagging_changes c, json_each(c.inverse, '$.steps') s, "
            "json_each(s.value, '$.removed') r WHERE json_valid(c.inverse) AND json_extract(r.value, '$[1]') LIKE ? "
            "AND COALESCE(c.title, '') NOT LIKE 'undo of %'",  # an undo's "removed" is what the change had set
            (ns + "%",)).fetchall()
    for (p,) in rows:
        name = str(p)[len(ns):].rstrip(">")
        if MARKER.fullmatch(name) and name != "hasTag":
            used.add(name)
    return used


def _kinds(info: dict) -> set[str]:
    """A Haystack tag's kinds, up its `is` chain (sensor: pointFunction, choice, marker)."""
    from baler.single import tagvocab

    tags, seen, todo = tagvocab.protos()["tags"], set(), list(info.get("is") or ())
    while todo:
        k = todo.pop()
        if k not in seen:
            seen.add(k)
            todo += list((tags.get(k) or {}).get("is") or ())
    return seen


def value_tag_ok(tag: str, used: set[str]) -> str | None:
    """Default-deny for a file's values cell: None when the tag may be set there, else why not. Allowed: a
    Haystack tag whose kind is a value (a number or text), or a tag this install's records carry as a value (a
    site's own capacities and labels: a round trip must still work). Never: what a record is or whether it can be
    commanded, a Haystack marker (whatever `used` says), a ref, the connector's or history's own tags."""
    from baler.single import edit, tagvocab

    if edit.command_affecting(tag):
        return edit.command_refusal(tag) + ", never from a file"
    if tag in STRUCTURE:
        return f"{tag} says what the record is: it is never set from a file"
    if _not_value(tag):
        return (f"{tag} isn't set in the values cell (its own column, a ref, the site's, the connector's or "
                "from history)")
    info = tagvocab.protos()["tags"].get(tag)
    if info is not None:
        if set(info.get("is") or ()) & _VALUE_KINDS:
            return None
        kinds = _kinds(info)
        if "marker" in kinds:
            return f"{tag} is a Haystack marker, not a value: put it in markers"
        return (f"{tag} is a Haystack {'/'.join(info.get('is') or ['value'])} tag, not a number or text: a file "
                "doesn't set it (set it in the record editor)")
    if tag in used:
        return None
    return (f"{tag} isn't a Haystack value tag or one this site's records already carry: add it once in the "
            "record editor, then files can change it")


class TableError(ValueError):
    pass


def _ref_tag_ok(tag) -> bool:
    return isinstance(tag, str) and bool(REF_TAG.fullmatch(tag)) and tag not in STRUCTURAL_REFS


def parse_table(text: str) -> list[list[str]]:
    """Rows of cells from pasted or uploaded text: tab-separated (a spreadsheet's copy), else ; or , (CSV)."""
    if not isinstance(text, str):
        raise TableError("send the table as text")
    lines = [x for x in text.lstrip("﻿").splitlines() if x.strip()]
    head = "\n".join(lines[:20])
    delim = "\t" if "\t" in head else ";" if head.count(";") > head.count(",") else ","
    try:
        return [[c.strip() for c in row] for row in csv.reader(lines, delimiter=delim)]
    except csv.Error as exc:  # a cell over the csv module's limit, a stray NUL...
        raise TableError(f"the table can't be read as CSV: {exc}") from None


def _site_state(app, site):
    from baler.single.tagwork import state

    snap, _ident = state(app, site)
    site_uri = tagops._site(app, snap, site)
    sid = next(k for k, s in snap["sites"].items() if s["uri"] == site_uri)
    equips = {k: e for k, e in snap["equips"].items() if e.get("site") == sid}
    names = defaultdict(list)
    for e in equips.values():
        if e.get("dis"):
            names[str(e["dis"]).strip().lower()].append(e)
    return snap, site_uri, sid, equips, names


def _lookup(names, name: str):
    """(equip, None) or (None, why)."""
    got = names.get(name.strip().lower(), [])
    if len(got) == 1:
        return got[0], None
    return None, ("no equip of that name on this site" if not got else f"{len(got)} equips have that name")


# ------------------------------------------------------------------ refs from a table

def refs_from_table(app, site: str | None, tag: str, rows=None, text: str | None = None) -> tuple[list[dict], dict]:
    if not _ref_tag_ok(tag):
        raise TableError("the ref tag ends in Ref (ahuRef, airRef...), and isn't siteRef, equipRef or spaceRef")
    if rows is None:
        rows = parse_table(text or "")
    if not isinstance(rows, list) or not all(isinstance(r, list) for r in rows):
        raise TableError("rows: [[equip, parent], ...], or text: the table")
    if not rows or len(rows) > 5000:
        raise TableError("1 to 5000 rows of: equip, parent")
    _snap, _site_uri, _sid, _equips, names = _site_state(app, site)
    ops, unknown, problems, unchanged, header = [], [], [], 0, None
    seen: dict[str, tuple[int, str | None]] = {}  # equip id: (row, parent id)
    for i, row in enumerate(rows, 1):
        cells = [str(c).strip() for c in row] + ["", ""]
        name, parent = cells[0], cells[1]
        if not name and not parent:
            continue
        e, why = _lookup(names, name)
        t, pwhy = _lookup(names, parent) if parent else (None, None)
        if i == 1 and e is None and (t is None or not parent) and why.startswith("no equip") and \
                any(w in c.lower() for c in cells[:2] for w in ("equip", "parent", "name", "child", tag.lower())):
            header = cells[:2]  # a header row (equip, parent): names nothing (shown in the preview)
            continue
        if e is None:
            unknown.append({"row": i, "name": name, "reason": why})
            continue
        if parent and t is None:
            unknown.append({"row": i, "name": parent, "reason": pwhy})
            continue
        if t is not None and t["id"] == e["id"]:
            problems.append({"row": i, "name": name, "reason": "an equip can't refer to itself"})
            continue
        key = e["id"]
        if key in seen:
            if seen[key][1] != (t or {}).get("id"):
                problems.append({"row": i, "name": name, "reason": f"listed again (row {seen[key][0]}) with "
                                                                    "another parent; the first is kept"})
            continue
        seen[key] = (i, (t or {}).get("id"))
        have = e["tags"].get(tag)
        if t is None:
            if have is None:
                unchanged += 1
            else:
                ops.append({"op": "tags", "id": e["uri"], "set": {}, "remove": [tag]})
        elif have == "@" + t["id"]:
            unchanged += 1
        else:
            ops.append({"op": "tags", "id": e["uri"], "set": {tag: {"ref": t["uri"]}}})
    return ops, {"tag": tag, "rows": len(rows) - bool(header), "header": header, "refs": len(ops), "unchanged": unchanged,
                 "unknown": unknown, "problems": problems}


# ------------------------------------------------------------------ the site as a CSV grid, and back

def _point_markers(p) -> list[str]:
    return sorted(set(p["markers"]) - POINT_HIDDEN)


def _equip_markers(e) -> list[str]:
    return sorted(set(e["markers"]) - {"equip"})


def _site_points(snap, sid, equips):
    return {k: p for k, p in snap["points"].items() if p.get("equip") in equips or
            (not p.get("equip") and p.get("site") in (sid, None))}


_FORMULA = ("=", "+", "-", "@", "'", "\t", "\r")


def _cell(v) -> str:
    """A cell a spreadsheet won't take for a formula: a ' in front of = + - @ ' tab CR."""
    v = "" if v is None else str(v)
    return "'" + v if v.startswith(_FORMULA) else v


def _uncell(v: str) -> str:
    return v.strip().removeprefix("'")


def _equip_names(equips, names) -> dict[str, str]:
    """Each equip as the CSV names it: its name, or @id when it has none or shares it with another."""
    return {k: (str(e["dis"]).strip() if str(e.get("dis") or "").strip()
                and len(names.get(str(e["dis"]).strip().lower(), [])) == 1 else "@" + k)
            for k, e in equips.items()}


def _ref_cell(v, ename) -> str:
    tid = v[1:] if isinstance(v, str) and v.startswith("@") else None
    return ename.get(tid) or (str(v) if v else "")


def _not_value(tag: str) -> bool:
    return tag in NOT_VALUES or tag.endswith("Ref") or re.match(r"src[A-Z]", tag) is not None


def _values_by_id(app, sites: dict | None = None) -> dict[str, dict]:
    """Every equip's and point's value tags, as the values cell has them (the edit API's form). `sites`, when
    given, is filled with each one's site name (through its equip for a point on none of its own)."""
    import openhay as oh

    from baler.single.tagchanges import _plain

    out, site_ref, equip_ref, site_dis, src_site = {}, {}, {}, {}, {}
    for r in app.backend.read_filter("site or equip or point", None):
        rid = str(r["id"].id)
        if "site" in r:
            site_dis[rid] = str(r.get("dis") or rid)
            continue
        out[rid] = {k: _plain(v) for k, v in r.items()
                    if v is not oh.MARKER and not isinstance(v, oh.Ref) and not _not_value(k)}
        site_ref[rid] = str(r["siteRef"].id) if isinstance(r.get("siteRef"), oh.Ref) else None
        equip_ref[rid] = str(r["equipRef"].id) if isinstance(r.get("equipRef"), oh.Ref) else None
        src_site[rid] = r.get("srcSite") if isinstance(r.get("srcSite"), str) else None
    if sites is not None:
        for rid in out:
            s = site_ref[rid] or site_ref.get(equip_ref[rid] or "")  # its own, its equip's, or where it was read
            sites[rid] = site_dis.get(s or "") or src_site[rid] or src_site.get(equip_ref[rid] or "") or "no site"
    return out


def _values_cell(vals: dict) -> str:
    return json.dumps(dict(sorted(vals.items())), ensure_ascii=False, separators=(", ", ": ")) if vals else ""


def _fact_cell(e, tag: str) -> str:
    """#532: a unit fact as its column has it: text as it is, a number as written, nothing for none (or a marker)."""
    v = (e or {"tags": {}})["tags"].get(tag)
    return "" if v is None or v is True or isinstance(v, (dict, list)) else str(v)


def export_csv(app, site: str | None) -> str:
    snap, _site_uri, sid, equips, names = _site_state(app, site)
    points = _site_points(snap, sid, equips)
    refs = sorted({t for e in equips.values() for t in e["tags"] if _ref_tag_ok(t)})
    dis = {k: str(e.get("dis") or "") for k, e in equips.items()}
    ename = _equip_names(equips, names)
    vals = _values_by_id(app)
    out = io.StringIO()
    w = csv.writer(out, lineterminator="\n")
    w.writerow(COLS + refs)
    for k, e in sorted(equips.items(), key=lambda kv: (dis[kv[0]].lower(), kv[0])):
        w.writerow([_cell(x) for x in ["equip", k, dis[k], "", " ".join(_equip_markers(e)), "", "", "",
                                          _values_cell(vals.get(k, {})), *(_fact_cell(e, t) for t in UNIT_FACTS)]
                    + [_ref_cell(e["tags"].get(t), ename) for t in refs]])
    for k, p in sorted(points.items(), key=lambda kv: (dis.get(kv[1].get("equip"), "").lower(), kv[1]["name"].lower(), kv[0])):
        w.writerow([_cell(x) for x in ["point", k, p["name"], ename.get(p.get("equip"), ""), " ".join(_point_markers(p)),
                                       p.get("unit") or "", p.get("kind") or "Number", p.get("path") or "",
                                       _values_cell(vals.get(k, {})), *[""] * len(UNIT_FACTS)]
                    + [""] * len(refs)])
    return out.getvalue()


def import_csv(app, site: str | None, text: str, scope=None) -> tuple[list[dict], dict]:
    from baler import haystack_api as ha
    from baler.single.tagwork import _slug

    if not isinstance(text, str) or not text.strip():
        raise TableError("send the CSV file's text (csv)")
    reader = csv.DictReader(io.StringIO(text.lstrip("﻿")))
    try:
        header = [h.strip() for h in (reader.fieldnames or [])]
    except csv.Error as exc:
        raise TableError(f"the header row can't be read as CSV: {exc}") from None
    reader.fieldnames = header
    if "type" not in header or "id" not in header:
        raise TableError("the file needs its header row, with at least the type and id columns (export one first)")
    refcols = [h for h in header if _ref_tag_ok(h)]
    unknown_cols = [h for h in header if h and h not in COLS and h not in refcols]
    snap, site_uri, sid, equips, names = _site_state(app, site)
    points = _site_points(snap, sid, equips)
    ename = _equip_names(equips, names)
    where: dict[str, str] = {}
    vals = _values_by_id(app, where)
    used = _value_tags_used(app, vals)
    problems: list[dict] = []
    not_imported: list[dict] = []
    cells = 0

    def bad(row, col, value, why):
        problems.append({"row": row, "column": col, "value": value, "reason": why})

    def skip(row, r, col, value, why):
        """A row not imported at all: a problem, and named in not_imported."""
        bad(row, col, value, why)
        not_imported.append({"row": row, "type": r.get("type", ""), "id": r.get("id", ""),
                             "name": r.get("name", ""), "reason": why})

    def values_of(row, value, have, markers=frozenset()):
        """The values cell against the record's (have): (set, remove), or None (reported) when it can't be read.
        A value that can't be set from a file (a date, a list, true/false...) is reported and left as it is;
        so is a tag the record has, or its markers cell gives, as a marker (a value would replace it)."""
        from baler import record_edit
        from baler.single.tagchanges import ChangeError, _check_value

        if not value:
            want = {}
        else:
            try:
                want = json.loads(value)
            except ValueError:
                want = None
            if not isinstance(want, dict):
                bad(row, "values", value, 'values is one JSON object: {"tag": value, ...} (export one to see)')
                return None
        sets = {}
        for t, v in want.items():
            if t in have and have[t] == v:
                continue
            try:
                record_edit._check_tag(t)
                why = value_tag_ok(t, used)
                if why:
                    raise ValueError(why)
                if t in markers:
                    raise ValueError(f"{t} is a marker on this record: a value would replace it")
                if isinstance(v, str) and len(v) > MAX_VALUE:
                    raise ValueError(f"{t}: {len(v):,} characters; a value from a file is at most {MAX_VALUE:,}")
                if v is True or v is False:
                    raise ValueError(f"{t}: a marker goes in markers; true/false can't be set from a file")
                _check_value("urn:x", t, v)
            except (ValueError, ChangeError) as exc:
                bad(row, "values", f"{t}: {json.dumps(v, ensure_ascii=False)}", str(exc))
                continue
            sets[t] = v
        from baler.single import edit

        gone = sorted(set(have) - set(want))
        for t in edit.command_removals(gone):  # a limit left out of the cell stays: taking it away is the admin's
            bad(row, "values", t, edit.command_refusal(t, removing=True) + ", never from a file")
        return sets, [t for t in gone if not edit.command_removal_refused(t)]

    def markers_of(row, col, value, rec, hidden):
        """The marker cell as a set, or None (reported) when a word can't be a marker of this record. A command
        marker (edit.command_affecting) the record hasn't got is reported, never dropped: hidden from the cell or
        not (writable on a point), a file doesn't make a point commandable."""
        from baler.single import edit

        typed = set(value.split())
        for w in sorted(typed):
            if edit.command_affecting(w) and (rec["tags"].get(w) if rec else None) is not True:
                bad(row, col, value, edit.command_refusal(w) + ", never from a file")
                return None
        words = typed - hidden
        from baler.single import clinical

        for w in sorted(words):
            why = clinical.check_tag(w)  # #408: "Clinical" would protect nothing: said so, before anything else
            if why:
                bad(row, col, value, why)
                return None
            if not MARKER.fullmatch(w):
                bad(row, col, value, f"{w!r} isn't a tag name (a letter, then letters, digits or _)")
                return None
            v = rec["tags"].get(w) if rec else None
            if w in STRUCTURE and v is not True:  # one it already has may stay
                bad(row, col, value, f"{w} says what the record is: it isn't set from a file")
                return None
            if w in NOT_MARKERS or w.endswith("Ref") or (v is not None and v is not True):
                bad(row, col, value, f"{w} is a value on this record, not a marker")
                return None
        one = words & tv.ONE_OF
        if len(one) > 1 and not one <= set((rec or {}).get("markers") or ()):  # both there already: the problem list's
            bad(row, col, value, f"{' and '.join(sorted(one))} on one point: pick one of sensor, cmd, sp, synthetic")
            return None
        return words

    def facts_of(row, r, rec):
        """#532: the unit's facts columns given on this row, against the record's: (set, remove)."""
        sets, gone = {}, []
        for t in UNIT_FACTS:
            if t not in r:  # not given on this row
                continue
            v = r[t].strip()
            if v == _fact_cell(rec, t).strip():  # as exported (a cell is read without the spaces at its ends)
                continue
            if len(v) > MAX_VALUE:
                bad(row, t, v[:40], f"{len(v):,} characters; a value from a file is at most {MAX_VALUE:,}")
            elif v:
                sets[t] = v
            else:
                gone.append(t)
        return sets, gone

    rows = []
    try:
        for row in reader:
            # a cell missing at the end of a short row (None) is a column not given, not an empty one
            rows.append((reader.line_num, {k: _uncell(v) for k, v in row.items() if k is not None and v is not None}))
    except csv.Error as exc:
        raise TableError(f"row {reader.line_num} can't be read as CSV: {exc}") from None
    if len(rows) > 50000:
        raise TableError("at most 50,000 rows")

    # new equips first (an equip row with no id): their names are then known to the points and refs
    made, new_names = [], {}
    for line, r in rows:
        if r.get("type", "").lower() != "equip" or r.get("id"):
            continue
        name = r.get("name", "")
        if not name:
            skip(line, r, "name", "", "a new equip (no id) needs a name")
            continue
        if names.get(name.lower()) or name.lower() in new_names:
            skip(line, r, "name", name, "an equip of that name is on this site already (give its id to change it)")
            continue
        uri = f"urn:equip:tag/{_slug(site_uri.split(':', 2)[-1])}/{_slug(name)}"
        if any(e["uri"] == uri for e in snap["equips"].values()) or uri in {m["id"] for m in made}:
            skip(line, r, "name", name, f"its id {uri} is taken")
            continue
        ms = markers_of(line, "markers", r.get("markers", ""), None, {"equip"})
        if ms is None:
            skip(line, r, "markers", r.get("markers", ""), "its markers can't be read (above): the equip isn't made")
            continue
        vs = values_of(line, r.get("values", ""), {}, ms) or ({}, [])
        fs = facts_of(line, r, None)[0]
        cells += 1 + bool(ms) + bool(vs[0]) + len(fs)
        new_names[name.lower()] = {"id": None, "uri": uri, "dis": name}
        made.append({"op": "equip", "id": uri, "dis": name, "site": site_uri,
                     "tags": {**dict.fromkeys(sorted(ms), True), **vs[0], **fs}})

    def target(line, col, value):
        if value.startswith("@") and value[1:] in equips:  # an equip by its id
            return equips[value[1:]]
        e, why = _lookup(names, value)
        if e is None and value.lower() in new_names:
            return new_names[value.lower()]
        if e is None:
            bad(line, col, value, why)
        return e

    by_id = {"@" + k: ("equip", e) for k, e in equips.items()}
    by_id.update({"@" + k: ("point", p) for k, p in points.items()})
    tag_ops: dict[str, dict] = {}
    ref_ops, move_ops, done = [], [], {}

    def tags_op(uri):
        return tag_ops.setdefault(uri, {"op": "tags", "id": uri, "set": {}, "remove": []})

    for line, r in rows:
        typ, rid = r.get("type", "").lower(), r.get("id", "")
        if typ == "equip" and not rid:
            new = new_names.get(r.get("name", "").lower())
            for c in refcols:  # a new equip's refs, once it is made
                if new and r.get(c):
                    t = target(line, c, r[c])
                    if t is not None and t is not new:
                        cells += 1
                        ref_ops.append({"op": "tags", "id": new["uri"], "set": {c: {"ref": t["uri"]}}})
            continue
        if typ not in ("equip", "point"):
            skip(line, r, "type", r.get("type", ""), "type is equip or point")
            continue
        if typ == "point" and not rid:
            skip(line, r, "id", "", "a point isn't made from a file: points come in through the site's connector "
                                    "(tag them once they are here)")
            continue
        rid = rid if rid.startswith("@") else "@" + rid
        got = by_id.get(rid)
        if got is None:
            if rid[1:] in where:
                from baler.single import access

                # a site-limited caller isn't told what other sites are called
                named = f" ({where[rid[1:]]})" if scope is None or not access.limited(scope) else ""
                skip(line, r, "id", rid, f"a record of another site{named}: a file edits the site it "
                                         "was exported from")
            else:
                skip(line, r, "id", rid, "no such record on this site")
            continue
        if rid in done:
            skip(line, r, "id", rid, f"listed again (row {done[rid]}): only the first row is read")
            continue
        done[rid] = line
        kind, rec = got
        if kind != typ:
            skip(line, r, "type", r.get("type", ""), f"this record is a {kind}")
            continue
        if "values" in r:
            marks = {w for w, x in rec["tags"].items() if x is True} | set((r.get("markers") or "").split())
            vs = values_of(line, r["values"], vals.get(rid[1:], {}), marks)
            if vs and (vs[0] or vs[1]):
                cells += 1
                op = tags_op(rec["uri"])
                op["set"].update(vs[0])
                op["remove"] += vs[1]
        if "name" in r and r["name"] and r["name"] != (str(rec.get("dis") or "") if kind == "equip" else rec["name"]).strip():
            bad(line, "name", r["name"], "a name is only read here (rename it in the record editor)")
        if "markers" in r:
            hidden = {"equip"} if kind == "equip" else POINT_HIDDEN
            want = markers_of(line, "markers", r["markers"], rec, hidden)
            have = set(_equip_markers(rec) if kind == "equip" else _point_markers(rec))
            if want is not None and want != have:
                cells += 1
                op = tags_op(rec["uri"])
                op["set"].update(dict.fromkeys(sorted(want - have), True))
                op["remove"] += sorted(have - want)
        if kind == "equip":
            fs, fgone = facts_of(line, r, rec)
            if fs or fgone:
                cells += len(fs) + len(fgone)
                op = tags_op(rec["uri"])
                op["set"].update(fs)
                op["remove"] += fgone
            for c in refcols:
                if c not in r:  # not given on this row
                    continue
                v, cur = r[c], rec["tags"].get(c)
                if v == _ref_cell(cur, ename):  # as exported
                    continue
                if not v:
                    if cur is not None:
                        cells += 1
                        ref_ops.append({"op": "tags", "id": rec["uri"], "set": {}, "remove": [c]})
                    continue
                t = target(line, c, v)
                if t is None:
                    continue
                if t["id"] == rec["id"]:
                    bad(line, c, v, "an equip can't refer to itself")
                elif t["id"] is None or cur != "@" + t["id"]:
                    cells += 1
                    ref_ops.append({"op": "tags", "id": rec["uri"], "set": {c: {"ref": t["uri"]}}})
            for c in ("equip", "unit"):
                if r.get(c):
                    bad(line, c, r[c], "an equip has no " + c + " here")
            continue
        for c in refcols:
            if r.get(c):
                bad(line, c, r[c], "refs are set on equips here, not points")
        for c, label in UNIT_FACTS.items():
            if r.get(c):
                bad(line, c, r[c], f"{label.lower()} is the unit's: set it on its equip's row")
        if "unit" in r and r["unit"] != (rec.get("unit") or ""):
            if r["unit"] and not ha._unit_known(r["unit"]):
                bad(line, "unit", r["unit"], "not a Haystack unit")
            else:
                cells += 1
                op = tags_op(rec["uri"])
                if r["unit"]:
                    op["set"]["unit"] = r["unit"]
                else:
                    op["remove"].append("unit")
        if "kind" in r and r["kind"] != (rec.get("kind") or "Number"):
            if r["kind"] not in KINDS:
                bad(line, "kind", r["kind"], "kind is Number, Bool or Str")
            else:
                cells += 1
                tags_op(rec["uri"])["set"]["kind"] = r["kind"]
        if "equip" in r:
            cur = equips.get(rec.get("equip"))
            if cur is not None and r["equip"] == ename[cur["id"]]:  # as exported
                pass
            elif not r["equip"]:
                if cur is not None:
                    cells += 1
                    move_ops.append({"op": "unassign", "id": rec["uri"]})
            elif cur is None or r["equip"].lower() != str(cur.get("dis") or "").lower():
                t = target(line, "equip", r["equip"])
                if t is not None and (cur is None or t["uri"] != cur["uri"]):
                    cells += 1
                    move_ops.append({"op": "move", "id": rec["uri"], "equip": t["uri"]})
    ops = made + [o for o in tag_ops.values() if o["id"] in {e["uri"] for e in equips.values()}] + ref_ops \
        + move_ops + [o for o in tag_ops.values() if o["id"] not in {e["uri"] for e in equips.values()}]
    ops = [o for o in ops if o["op"] != "tags" or o["set"] or o.get("remove")]
    for o in ops:
        if o["op"] == "tags" and "remove" in o and not o["remove"]:
            del o["remove"]
    return ops, {"rows": len(rows), "cells": cells, "new_equips": [m["dis"] for m in made],
                 "unknown_columns": unknown_cols, "problems": problems, "not_imported": not_imported,
                 "summary": _summary(len(rows), not_imported)}


def _summary(rows: int, skipped: list[dict]) -> list[str]:
    """One line per reason a row wasn't imported, rows of another site as one ("of another site (X)")."""
    by: dict[str, list[dict]] = defaultdict(list)
    for s in skipped:
        by[re.sub(r" \(row \d+\)", "", s["reason"])].append(s)
    out = []
    for why, got in by.items():
        kinds = defaultdict(int)
        for s in got:
            kinds[s["type"] or "row"] += 1
        what = " and ".join(f"{n} {k}{'s' if n != 1 else ''}" for k, n in sorted(kinds.items()))
        out.append(f"{len(got)} of {rows} rows not imported ({what}): {why}")
    return out
