"""
The findings log as a spreadsheet (research file 15 §4.1; file 11 CX-9): built from the finding records, with
no retyping, so its figures are the screen's.

    GET /findings/export.xlsx?site=&state=all|open|closed      any role; a limited user exports their sites only

Sheets:
- Cover: site, period, time zone, currency, tariff, rule library version, who exported, when ("as of").
- Findings log: one row per finding, the core columns of §4.1. A closed finding keeps the evidence and rule
  version it was judged with: every figure comes from its creation snapshot.
- Charts: each finding's frozen chart (and the after-fix chart beside it once verification was proposed), with
  its legend written in the cells under it.
- Not judged: every unit and rule that could not be judged, and every unit judged on only some of its checks (#466),
  with the reason and what is missing.
- Evidence data: the samples behind each chart, so a reviewer can redraw and re-check it.
- History: every change, who, when, from, to.

Written with the standard library (zipfile): cells are inline strings or numbers, never formulas.
"""

from __future__ import annotations

import hashlib
import io
import math
import threading
import time
import zipfile
from contextlib import contextmanager
from datetime import datetime
from urllib.parse import quote
from xml.sax.saxutils import escape
from zoneinfo import ZoneInfo

from baler.single import findings as fx

MAX_EVIDENCE_ROWS = 200_000
MAX_FINDINGS = 2000  # rows in one export; more: export a site or a state at a time
MAX_CHARTS = 300     # findings drawn on the Charts sheet
EMU = 9525  # per pixel
_BAD = dict.fromkeys(list(range(9)) + [11, 12] + list(range(14, 32)))
_REL = "http://schemas.openxmlformats.org/officeDocument/2006/relationships"
_PKG = "http://schemas.openxmlformats.org/package/2006/relationships"
_HEAD = '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'


def _x(v) -> str:
    return escape(str(v).translate(_BAD))


def _col(i: int) -> str:
    s = ""
    i += 1
    while i:
        i, r = divmod(i - 1, 26)
        s = chr(65 + r) + s
    return s


class Sheet:
    def __init__(self, name: str, widths: list[int] | None = None):
        self.name, self.rows, self.widths, self.images = name[:31], [], widths or [], []

    def row(self, *cells, bold: bool = False) -> int:
        self.rows.append((list(cells), bold))
        return len(self.rows)  # 1-based

    def xml(self, drawing: bool) -> str:
        out = [_HEAD, f'<worksheet xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main" xmlns:r="{_REL}">']
        if self.widths:
            out.append("<cols>" + "".join(f'<col min="{i + 1}" max="{i + 1}" width="{w}" customWidth="1"/>'
                                          for i, w in enumerate(self.widths)) + "</cols>")
        out.append("<sheetData>")
        for r, (cells, bold) in enumerate(self.rows, 1):
            out.append(f'<row r="{r}">')
            for c, v in enumerate(cells):
                if v is None or v == "":
                    continue
                ref, style = f"{_col(c)}{r}", ' s="1"' if bold else ' s="2"'
                if isinstance(v, bool):
                    v = "yes" if v else "no"
                if isinstance(v, (int, float)) and math.isfinite(v):
                    out.append(f'<c r="{ref}"{style}><v>{v}</v></c>')
                else:
                    t = _x(str(v)[:32000])  # an inline string: text, never evaluated as a formula
                    out.append(f'<c r="{ref}" t="inlineStr"{style}><is><t xml:space="preserve">{t}</t></is></c>')
            out.append("</row>")
        out.append("</sheetData>")
        if drawing:
            out.append('<drawing r:id="rId1"/>')
        out.append("</worksheet>")
        return "".join(out)


def workbook(sheets: list[Sheet]) -> bytes:
    buf = io.BytesIO()
    z = zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED)
    ct = [_HEAD, ('<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types">'
          '<Default Extension="rels" ContentType="application/vnd.openxmlformats-package.relationships+xml"/>'
          '<Default Extension="xml" ContentType="application/xml"/><Default Extension="png" ContentType="image/png"/>'
          '<Override PartName="/xl/workbook.xml" ContentType="application/vnd.openxmlformats-officedocument.'
          'spreadsheetml.sheet.main+xml"/><Override PartName="/xl/styles.xml" ContentType="application/vnd.'
          'openxmlformats-officedocument.spreadsheetml.styles+xml"/>')]
    rels, sheets_xml = [], []
    img_n = drw_n = 0
    for i, s in enumerate(sheets, 1):
        ct.append(f'<Override PartName="/xl/worksheets/sheet{i}.xml" ContentType="application/vnd.openxmlformats-'
                  'officedocument.spreadsheetml.worksheet+xml"/>')
        rels.append(f'<Relationship Id="rId{i}" Type="{_REL}/worksheet" Target="worksheets/sheet{i}.xml"/>')
        sheets_xml.append(f'<sheet name="{_x(s.name)}" sheetId="{i}" r:id="rId{i}"/>')
        z.writestr(f"xl/worksheets/sheet{i}.xml", s.xml(bool(s.images)))
        if not s.images:
            continue
        drw_n += 1
        ct.append(f'<Override PartName="/xl/drawings/drawing{drw_n}.xml" ContentType="application/vnd.'
                  'openxmlformats-officedocument.drawing+xml"/>')
        z.writestr(f"xl/worksheets/_rels/sheet{i}.xml.rels",
                   f'{_HEAD}<Relationships xmlns="{_PKG}"><Relationship Id="rId1" Type="{_REL}/drawing" '
                   f'Target="../drawings/drawing{drw_n}.xml"/></Relationships>')
        anchors, drels = [], []
        for k, (col, row, png, w, h) in enumerate(s.images, 1):
            img_n += 1
            z.writestr(f"xl/media/image{img_n}.png", png)
            drels.append(f'<Relationship Id="rId{k}" Type="{_REL}/image" Target="../media/image{img_n}.png"/>')
            anchors.append(
                f'<xdr:oneCellAnchor><xdr:from><xdr:col>{col}</xdr:col><xdr:colOff>0</xdr:colOff><xdr:row>{row}'
                f'</xdr:row><xdr:rowOff>0</xdr:rowOff></xdr:from><xdr:ext cx="{w * EMU}" cy="{h * EMU}"/><xdr:pic>'
                f'<xdr:nvPicPr><xdr:cNvPr id="{k + 1}" name="chart {k}"/><xdr:cNvPicPr/></xdr:nvPicPr><xdr:blipFill>'
                f'<a:blip r:embed="rId{k}"/><a:stretch><a:fillRect/></a:stretch></xdr:blipFill><xdr:spPr><a:xfrm>'
                f'<a:off x="0" y="0"/><a:ext cx="{w * EMU}" cy="{h * EMU}"/></a:xfrm><a:prstGeom prst="rect">'
                '<a:avLst/></a:prstGeom></xdr:spPr></xdr:pic><xdr:clientData/></xdr:oneCellAnchor>')
        z.writestr(f"xl/drawings/drawing{drw_n}.xml",
                   f'{_HEAD}<xdr:wsDr xmlns:xdr="http://schemas.openxmlformats.org/drawingml/2006/spreadsheetDrawing" '
                   f'xmlns:a="http://schemas.openxmlformats.org/drawingml/2006/main" xmlns:r="{_REL}">'
                   + "".join(anchors) + "</xdr:wsDr>")
        z.writestr(f"xl/drawings/_rels/drawing{drw_n}.xml.rels",
                   f'{_HEAD}<Relationships xmlns="{_PKG}">' + "".join(drels) + "</Relationships>")
    rels.append(f'<Relationship Id="rId{len(sheets) + 1}" Type="{_REL}/styles" Target="styles.xml"/>')
    ct.append("</Types>")
    z.writestr("[Content_Types].xml", "".join(ct))
    z.writestr("_rels/.rels", f'{_HEAD}<Relationships xmlns="{_PKG}"><Relationship Id="rId1" '
               f'Type="{_REL}/officeDocument" Target="xl/workbook.xml"/></Relationships>')
    z.writestr("xl/workbook.xml", f'{_HEAD}<workbook xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main" '
               f'xmlns:r="{_REL}"><sheets>' + "".join(sheets_xml) + "</sheets></workbook>")
    z.writestr("xl/_rels/workbook.xml.rels", f'{_HEAD}<Relationships xmlns="{_PKG}">' + "".join(rels) + "</Relationships>")
    z.writestr("xl/styles.xml", f'{_HEAD}<styleSheet xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main">'
               '<fonts count="2"><font><sz val="11"/><name val="Calibri"/></font><font><b/><sz val="11"/><name '
               'val="Calibri"/></font></fonts><fills count="2"><fill><patternFill patternType="none"/></fill><fill>'
               '<patternFill patternType="gray125"/></fill></fills><borders count="1"><border><left/><right/><top/>'
               '<bottom/><diagonal/></border></borders><cellStyleXfs count="1"><xf numFmtId="0" fontId="0" fillId="0" '
               'borderId="0"/></cellStyleXfs><cellXfs count="3"><xf numFmtId="0" fontId="0" fillId="0" borderId="0" '
               'xfId="0"/><xf numFmtId="0" fontId="1" fillId="0" borderId="0" xfId="0" applyFont="1" applyAlignment="1">'
               '<alignment vertical="top" wrapText="1"/></xf><xf numFmtId="0" fontId="0" fillId="0" borderId="0" '
               'xfId="0" applyAlignment="1"><alignment vertical="top" wrapText="1"/></xf></cellXfs></styleSheet>')
    z.close()
    return buf.getvalue()


# ------------------------------------------------------------------ the log

COLUMNS = [
    ("Number", 9), ("Date raised", 18), ("Name", 36), ("Description (observation)", 48), ("Equipment (as in the BAS)", 18),
    ("Point at fault", 30), ("Location", 24), ("Severity class", 12), ("Evidence window", 34), ("Points used", 36),
    ("Chart", 16),
    ("Rule and version", 30), ("Thresholds and delays", 40), ("Assumptions, each with its source", 50),
    ("Data sufficiency", 36), ("Recommended correction", 48), ("Benefits", 30), ("Annual energy savings", 16),
    ("Annual cost savings", 16), ("Tariff used", 24), ("Implementation cost", 16), ("Simple payback (years)", 12),
    ("Responsible party", 24), ("Status", 22), ("Won't fix reason", 24), ("Due date", 18), ("Age (days)", 10), ("Corrected on", 18),
    ("Corrected by", 18), ("What was found and done", 40), ("Actual cost", 12), ("Projected savings", 14),
    ("Verification result", 30), ("Verification method", 44), ("Verified on", 18), ("Verified by", 18),
    ("After-fix chart", 16), ("Recurrences (dates)", 28), ("Estimated cost per day", 16), ("Cost formula", 50),
    ("Work order", 14), ("Evidence checksum (SHA-256)", 30)]
NONE = "not recorded"
_COL = {n: i for i, (n, _w) in enumerate(COLUMNS)}


def _thresholds(rule: dict) -> str:
    """#507: the limits and delays the rule held when it raised the finding, as its page says them (the rule frozen
    with its evidence: its description, "more than 3°F from its setpoint for an hour"), a calc's parameters and
    overrides, and their source where the rule records one. A pack rule edited since it shipped also gives its
    code as run, where the reader may see code: its description may no longer be its limits."""
    from baler.single import rule_packs

    if rule.get("withheld"):  # #408: a withheld finding's evidence (findings.withhold_snapshot): not its rule's limits
        return "withheld: its unit is now marked as serving clinical rooms, so this rule no longer judges it"
    if rule.get("thresholds") and not rule.get("code") and not rule.get("definition"):
        return rule["thresholds"]  # built in: Not reporting's limit, with its setting
    pack = rule.get("pack") or {}
    shipped = rule_packs.RULES.get(pack.get("key") or rule.get("pack_rule") or "")
    desc = rule.get("description") or (shipped or {}).get("description") if pack.get("as_shipped", True) else \
        rule.get("description")
    parts = [desc.rstrip(".")] if desc else []
    if rule.get("definition"):
        d = rule["definition"]
        params = d.get("params") or {}
        ps = "; ".join(f"{k} = {v.get('default')} {v.get('unit') or ''}".strip() for k, v in params.items()
                       if isinstance(v, dict))
        ovs = "; ".join(f"{o.get('param')} = {o.get('value')} on {o.get('scope')}" for o in rule.get("overrides") or [])
        parts += [x for x in (f"look-back {d.get('lookback_min')} min" if d.get("lookback_min") else "",
                              f"parameters: {ps}" if ps else "", f"overrides: {ovs}" if ovs else "") if x]
        if not desc and d.get("expr"):
            parts.append(f"expression: {d['expr']}")
    elif rule.get("code") and (not shipped or not pack.get("as_shipped", False) or not desc):
        parts.append(f"code as run: {rule['code']}")  # a rule a person wrote or edited: its limits are its code
    if shipped and pack.get("as_shipped"):
        parts.append(f"source: {shipped['thresholds']}")
    return "; ".join(parts) or NONE


def _num(v):
    return v if isinstance(v, (int, float)) and not isinstance(v, bool) else NONE


def provisional(m: dict) -> list[str]:
    """Why the log's figures may still change, or are not to be relied on as they stand. The reasons mirror the
    dashboards' provisional report (the period runs to now; the data is doubtful; data uncertain or failed), said
    for findings. Empty: final as of its date."""
    why = []
    rows = [r["full"] for r in m["rows"]]
    live = [f["ref"] for f in rows if f["judgeable"].get("on") and f["state"] in fx.OPEN]
    if live:
        why.append(f"the period runs to now: {len(live)} finding{'s are' if len(live) != 1 else ' is'} still happening "
                   f"({', '.join(live[:10])}{', ...' if len(live) > 10 else ''}), so duration, age and cost are still growing")
    # judgeable(), through public(): the positive verdict on part of its points is said as partial, not "not judged"
    part = [f"{f['ref']} ({f['judgeable']['partial']})" for f in rows if f["judgeable"].get("on")
            and f["judgeable"].get("partial") and not f["judgeable"].get("persists")]  # said in its own sentence
    if part:
        why.append(f"{len(part)} finding{'s are' if len(part) != 1 else ' is'} a fault now judged on part of "
                   f"{'their' if len(part) != 1 else 'its'} points: {', '.join(part[:10])}{', ...' if len(part) > 10 else ''}")
    # open ones only (a closed finding not judged now is on the Not judged sheet, not counted as open), by why: the
    # unit_health code judgeable() gives (its rule could not check it, or its data can't be judged), never a guess
    from baler.single import unit_health

    gaps: dict[str, list[str]] = {}
    for f in rows:
        if f["state"] in fx.OPEN and not f["judgeable"]["ok"] and not f["judgeable"].get("on"):
            code = f["judgeable"].get("code") or "finding_not_judged"
            gaps.setdefault("rule" if code in unit_health.RULE_CODES else code, []).append(f["ref"])
    for key, refs in gaps.items():
        one = len(refs) == 1
        cause = ("its rule could not check it" if one else "their rule could not check them") if key == "rule" else (
            "its points stopped reporting" if one else "their points stopped reporting") \
            if key == "finding_not_judged" else unit_health.CAUSE.get(key, key)
        why.append(f"{len(refs)} open finding{' is' if one else 's are'} not judged now: {cause} "
                   f"({', '.join(refs[:10])}{', ...' if len(refs) > 10 else ''}), so whether the fault is still on "
                   "is not known")
    waiting = [f["ref"] for f in rows if f["state"] == "fixed"]
    if waiting:
        why.append(f"{len(waiting)} fix{'es' if len(waiting) != 1 else ''} not yet verified "
                   f"({', '.join(waiting[:10])}{', ...' if len(waiting) > 10 else ''}): the verification result may change")
    doubtful = [r["full"]["ref"] for r in m["rows"]
                if any((s.get("sufficiency") or {}).get("outcome", "judged") != "judged" or not s.get("intact", True)
                       for s in r["full"]["snapshots"] if s.get("kind") in ("creation", "verification", "recompute"))
                or (r["first"].get("sufficiency") or {}).get("outcome", "judged") != "judged"]
    if doubtful:
        why.append(f"evidence data doubtful for {len(doubtful)} finding{'s' if len(doubtful) != 1 else ''} "
                   f"({', '.join(doubtful[:10])}{', ...' if len(doubtful) > 10 else ''})")
    # a snapshot no event of its finding produced (findings.snapshots): said, never used as its chart or evidence
    loose = [r["full"]["ref"] for r in m["rows"] if r["full"].get("unlinked_evidence")]
    if loose:
        why.append(f"{fx.UNLINKED} for {len(loose)} finding{'s' if len(loose) != 1 else ''} "
                   f"({', '.join(loose[:10])}{', ...' if len(loose) > 10 else ''}): a snapshot that is not the "
                   "finding's evidence (no event of it produced that snapshot, or it no longer matches its checksum)")
    if m["not_judged"]:
        why.append(f"{len(m['not_judged'])} unit{'s' if len(m['not_judged']) != 1 else ''} or rules not judged, "
                   "not reporting or checked on only some of their checks: findings may be missing for them")
    broken = [f"{r['full']['ref']} snapshot {s['id']}" for r in m["rows"]
              for s in r["full"]["snapshots"] + (r["full"].get("unlinked_evidence") or []) if not s.get("intact", True)]
    if broken:
        why.append("evidence does not match its checksum: " + ", ".join(broken))
    if m["cut"]:
        why.append(f"only the first {MAX_FINDINGS:,} findings are in this file")
    return why


def _no_samples(snap: dict) -> dict:
    """A snapshot without its samples (t, v): everything else about it, its checksum included."""
    if not snap or not snap.get("series"):
        return snap
    return {**snap, "series": [{k: v for k, v in ser.items() if k not in ("t", "v")} for ser in snap["series"]]}


def model(app, claims: dict, site: str | None, state: str = "all", now: float | None = None) -> dict:
    """The findings log as data, the one source for the spreadsheet, the PDF and the screen's own records:
    {chosen, tz, me, rows: [{full, first, after, cells}], cut, not_judged, cover, provisional, rules_sig}.
    cells follow COLUMNS; the Chart and After-fix chart cells say "chart" or not, each format says where.
    Raises access.NotFound for a site the caller doesn't reach."""
    from baler.single import access, findings_morning

    now = now or time.time()
    sc = access.scope(app, claims)
    sites = access.all_sites(app)
    if access.limited(sc):
        sites = [s for s in sites if sc.allows_site(s["uri"])]
    if site:
        uri = access.to_uri(site)
        chosen = [s for s in sites if s["uri"] == uri]
        if not chosen:
            raise access.NotFound(f"no such site: {site}")
    else:
        chosen = sites
    if site or access.limited(sc):
        listed = [f for s in chosen for f in fx.listing(app, sc, s["uri"], state, now, withheld=True)]
    else:  # every site, and the findings that have none (#408: and those withheld: a log is a record, said so)
        listed = fx.listing(app, sc, None, state, now, withheld=True)
    cut = len(listed) > MAX_FINDINGS
    listed = listed[:MAX_FINDINGS]
    multi = len({f["site"] for f in listed}) > 1  # more than one site: each number carries its site's short name
    if multi:
        for f in listed:
            f["ref"] = f["site_ref"]
    # building time: the sites' zone when their clocks agree (ranges.shared: by their rules, not their names); sites
    # on different clocks: a time on the cover is given on each, with its zone and its sites (#607), never the server's
    from baler.single import ranges

    zone_of = {s["uri"]: fx.site_tz(app, s["uri"]) for s in chosen}
    tz = ranges.shared(zone_of.values()) if zone_of else ranges.zone_of(app)
    clocks = ranges.clocks(zone_of.values())
    on: dict = {}
    for s in chosen:
        on.setdefault(clocks[zone_of[s["uri"]]], []).append(s["dis"])

    def at(t):
        return fx.local(t, tz) if tz else "; ".join(f"{fx.local(t, z)} ({', '.join(ns)})" for z, ns in on.items())
    me = fx.actor_of(app, claims)
    from baler.single import energy

    hidden = energy.hide_rates(claims)
    rows, currencies, tariffs = [], set(), set()
    n_charted, budget = 0, MAX_EVIDENCE_ROWS
    gate = fx.withheld_gate(app)  # #408: one decision for the whole log, not one (and every rule read) per row
    for f in listed:
        full = fx.public(app, fx.withhold(app, [fx.load(app, f["id"])], gate)[0], claims, now, full=True,
                         with_duration=False, tune=False)
        if multi:
            full["ref"] = full["site_ref"]
        snaps = full["snapshots"]
        first = snaps[0] if snaps else {}
        after = next((s for s in reversed(snaps) if s["kind"] == "verification"), None)
        # memory: a log of 2,000 findings must not hold every snapshot's samples at once. Keep the samples only
        # where a format uses them (the first MAX_CHARTS charted findings, and the evidence sheet's first
        # MAX_EVIDENCE_ROWS samples); every other snapshot keeps its record, checksum and sufficiency.
        charted = any(x and x.get("series") and (x.get("window") or {}).get("start") for x in (first, after))
        charted = charted and n_charted < MAX_CHARTS
        n_charted += charted
        samples = sum(len(ser.get("t") or []) for x in (first, after) if x for ser in x.get("series") or [])
        # how much of its samples the evidence sheet writes (in this order): all, part, or none
        in_evidence = None if not samples or budget <= 0 else "all" if budget >= samples else "part"
        keep = charted or budget > 0
        budget -= samples if budget > 0 else 0
        full["snapshots"] = [_no_samples(x) for x in snaps]
        if not keep:
            first, after = _no_samples(first), after and _no_samples(after)
        ftz = full["tz"]
        rule = first.get("rule") or {}
        cost = f.get("cost") or {}  # #478: the whole fault's cost now, with its period (findings.costs), as on its page
        if hidden:  # #476 review L3: a role that may not see rates gets the figure and the hours, not the rate
            cost = energy.redact(cost)
        mz = full.get("measure") or {}
        corr = full.get("correction") or {}
        cs = full.get("check_state") or {}
        if cost.get("currency"):
            currencies.add(cost["currency"])
        if cost.get("tariff"):
            tariffs.add(cost["tariff"])
        w = first.get("window") or {}
        has_chart = bool(w and first.get("series"))
        recur = [e for e in full["history"] if e["action"] == "recurred"]
        suff = first.get("sufficiency") or {}
        jd = full["judgeable"]
        if full["state"] == "verified":
            vres = "verified from the data, confirmed by a person"
        elif full["state"] == "fixed" and jd.get("persists"):  # one sentence: fixed, the fault still on
            vres = jd["persists"]
        elif full["state"] == "fixed" and not jd["ok"]:
            vres = f"{jd['words']}: {jd['clock']}"
        elif full["state"] == "fixed":
            vres = ("ready to confirm" if cs.get("status") == "ready" else
                    cs.get("reason") or f"waiting for the clear period ({cs.get('days_clear', 0)} of "
                                        f"{cs.get('of', '?')} days clear)")
        else:
            vres = "not verified"
        cells = [
            full["ref"], fx.local(full["created_at"], ftz), full["title"],
            f"{full['sentence']} {rule.get('description') or ''}".strip(), full["equip_dis"],
            full["at_fault"], full["location"] or NONE, full["class"],  # #481: at fault, as its page and link say it
            f"{w.get('start_local')} to {w.get('end_local')}" if w else NONE,
            "; ".join(f"{s.get('dis')} ({s.get('unit') or 'no unit'}, {s.get('role')})"
                      for s in first.get("series") or []) or NONE,
            "chart" if has_chart else (fx.no_chart_why(full, "Evidence") or "no chart"), f"{rule.get('name') or NONE}, version {rule.get('version') or NONE}",
            _thresholds(rule),
            "; ".join(f"{a.get('what')}: {a.get('value')} (source: {a.get('source')})"
                      for a in first.get("assumptions") or []) or NONE,
            suff.get("outcome") or NONE, full["action"] or NONE, mz.get("benefits") or NONE,
            f"{mz['annual_energy']} {mz.get('energy_unit') or ''}".strip() if mz.get("annual_energy") is not None else NONE,
            _num(mz.get("annual_cost")), cost.get("tariff") or "no tariff", _num(mz.get("implementation_cost")),
            _num(full.get("payback_years")), full["owner_name"] or NONE,
            f"{full['state_word']}; {full['withheld']}" if full.get("withheld") else full["state_word"],  # #408
            fx.wontfix_line(full, multi) or "not closed as won't fix", full["due_local"] or "no due date", round((now - full["start"]) / 86400, 1),
            fx.local(full["fixed_at"], ftz) or "not corrected", full["fixed_by"] or "not corrected",
            "; ".join(f"{label}: {text}" for label, text in fx.repair_says(corr)) or "not corrected",
            _num(corr.get("actual_cost")), _num(mz.get("annual_cost")), vres,
            ((after or {}).get("sufficiency") or {}).get("outcome") or (
                "the fault stays clear for the clear period over enough data, including the day types it happened on"
                if full["state"] in ("fixed", "verified") else "not verified"),
            fx.local(full["verified_at"], ftz) or "not verified", full["verified_by"] or "not verified",
            "chart" if after else (fx.no_chart_why(full, "After the fix") or "not yet"),
            (f"{full['recurrences']}: " + "; ".join(fx.local((e.get('detail') or {}).get('reversal_at') or e['at'], ftz)
                                                     for e in recur)) if recur else "0",
            # #476 review H4: a day's cost over the past 7 days, as Today ranks by; else the whole fault's figure
            (f"{cost['per_day_words']}{' (estimated)' if cost.get('estimated') else ''}" if cost.get("per_day") is not None
             else f"none in the past 7 days; {cost['text']}" if cost.get("costed")
             else f"a range: {cost['text']}: {cost.get('why')}" if cost.get("range")
             else f"not costed: {cost.get('why') or 'no cost basis'}"),
            cost.get("formula") or NONE, full["work_order"] or NONE, first.get("checksum") or NONE]
        rows.append({"full": full, "first": first, "after": after, "cells": cells, "has_chart": has_chart,
                     "charted": charted, "in_evidence": in_evidence})
    not_judged = []
    for s in chosen:
        for x in findings_morning.not_judged_rows(app, s["uri"], sc, now):
            not_judged.append((s["dis"], x["what"], x["reason"], x["since"], ", ".join(x["codes"])))
    dis = {s["uri"]: s["dis"] for s in chosen}
    for f in listed:
        if not f["judgeable"]["ok"] and not f["judgeable"].get("on"):  # judgeable(), through public(): not judged now
            # (a fault now judged on part of its points is judged: its row and the cover say it is partial)
            not_judged.append((dis.get(f["site"], ""), f"{f['ref']} {f['title']}",
                               f["judgeable"]["words"] + (f"; {f['judgeable']['clock']}"
                                                          if f["state"] == "fixed" else ""),
                               f["judgeable"]["since_local"] or "no readings stored",
                               f["judgeable"].get("code") or "finding_not_judged"))
        if (f.get("judged") or "").startswith("not judged"):
            not_judged.append((dis.get(f["site"], ""), f"{f['ref']} {f['title']}", f["judged"], f["start_words"],
                               "finding_not_judged"))
    with app.pool.connection() as conn:
        rules_sig = hashlib.sha256("".join(sorted(f"{i}:{c}" for i, c in conn.execute(
            "SELECT id, code FROM rules WHERE enabled = 1"))).encode()).hexdigest()[:12]
    period = (f"{at(min(f['start'] for f in listed))} to {at(now)}" if listed else "no findings")
    zones_said = (f"{tz} (each finding's times are in its site's zone)" if tz else
                  "each site's own: " + "; ".join(f"{z} ({', '.join(ns)})" for z, ns in on.items())
                  + " (each finding's times, and each time on this cover, are on its site's clock)")
    cover = [("Site", ", ".join(s["dis"] for s in chosen) or "no sites"), ("Period", period),
             ("Findings", f"{len(rows)} ({state})"), ("Time zone", zones_said),
             ("Currency", ", ".join(sorted(currencies)) or "no costs"),
             ("Tariff", "; ".join(sorted(tariffs)) or "no tariff"),
             ("Rule library version", f"enabled rules {rules_sig} (SHA-256 of their ids and code)"),
             ("Exported by", me["who"]), ("As of", at(now)),
             ("Frozen evidence", ("each finding's rule, window, samples and assumptions are as captured when it "
                                  "was raised; the checksum column lets a reviewer confirm the record matches")),
             ("Cost", ("each finding's cost is its whole fault's, from its start to its end or the date above, worked "
                       "out at that date as its page gives it; a cost frozen with its evidence is on its page, as "
                       "worked out then")),
             ("Numbers that are ours", ("clear period, coverage, comfort and not-reporting thresholds are site "
                                        "settings, not from a standard"))]
    first = next(iter(on), None)  # a running header's "as of": once, on the first clock, saying the rest differ
    m = {"chosen": chosen, "tz": tz or ranges.zone_of(app), "as_of": at(now), "me": me,
         "as_of_short": at(now) if tz or not first else f"{fx.local(now, first)} (times: each site's own clock)", "rows": rows, "cut": cut, "not_judged": not_judged, "cover": cover,
         "state": state, "now": now, "rules_sig": rules_sig}
    m["provisional"] = provisional(m)
    m["cover"].insert(0, ("Status", ("PROVISIONAL: " + "; ".join(m["provisional"])) if m["provisional"]
                          else "final as of its date: no finding in it is still happening, waiting for "
                               "verification or judged on doubtful data (ages count to the date above)"))
    return m


def file_name(m: dict, ext: str) -> str:
    label = m["chosen"][0]["dis"] if len(m["chosen"]) == 1 else "all-sites"
    return f"findings-{label}-{datetime.fromtimestamp(m['now'], ZoneInfo(m['tz'])).date()}.{ext}"


class Busy(Exception):
    """Another findings log is being made: one at a time, so two big ones never hold their memory together."""


_ONE = threading.Semaphore(1)
WAIT_S = 60


@contextmanager
def one_at_a_time():
    if not _ONE.acquire(timeout=WAIT_S):
        raise Busy("another findings log is being made: try again in a minute")
    try:
        yield
    finally:
        _ONE.release()


def build(app, claims: dict, site: str | None, state: str = "all", now: float | None = None) -> tuple[bytes, str]:
    """(xlsx bytes, file name). Raises access.NotFound for a site the caller doesn't reach, Busy while another
    findings log is being made for longer than WAIT_S."""
    with one_at_a_time():
        m = model(app, claims, site, state, now)
        return xlsx(m), file_name(m, "xlsx")


def xlsx(m: dict) -> bytes:
    from baler.single import findings_chart

    log = Sheet("Findings log", [w for _n, w in COLUMNS])
    log.row(*[n for n, _w in COLUMNS], bold=True)
    charts = Sheet("Charts", [80, 80])
    charts.row("Each finding's frozen chart (left) and, once verification was proposed, its after-fix chart (right). "
               "The legend under each says what each line is; shaded bands are the fault.", bold=True)
    evid = Sheet("Evidence data", [9, 14, 30, 10, 28, 14])
    evid.row("Number", "Snapshot", "Point", "Unit", "Time (site zone)", "Value", bold=True)
    hist = Sheet("History", [9, 22, 22, 18, 22, 22, 50])
    hist.row("Number", "When", "Who", "Action", "From", "To", "Note", bold=True)
    ev_rows = 0
    chart_col, after_col = _COL["Chart"], _COL["After-fix chart"]
    for r in m["rows"]:
        full, first, after = r["full"], r["first"], r["after"]
        ftz = full["tz"]
        cells = list(r["cells"])
        r0 = charts.row(f"{full['ref']} {full['title']} ({full['equip_dis']})", bold=True)
        if r["has_chart"] and r["charted"]:
            charts.images.append((0, r0, findings_chart.png(first, 560, 180), 560, 180))
            if after and after.get("series"):
                charts.images.append((1, r0, findings_chart.png(after, 560, 180), 560, 180))
            for _ in range(10):
                charts.row("")
            charts.row("Before: " + " | ".join(findings_chart.legend(first)),
                       ("After the fix: " + " | ".join(findings_chart.legend(after))) if after else "")
            cells[chart_col] = f"Charts row {r0}"
        elif r["has_chart"]:
            charts.row(f"chart left out: more than {MAX_CHARTS} charts; " + (
                "the Evidence data sheet holds its samples" if r["in_evidence"] == "all" else
                f"the Evidence data sheet holds the first of its samples, up to its {MAX_EVIDENCE_ROWS:,} rows"
                if r["in_evidence"] == "part" else
                f"its samples are past the Evidence data sheet's {MAX_EVIDENCE_ROWS:,} rows too")
                + " (export one site or one state at a time to chart the rest)")
            cells[chart_col] = "chart left out: too many charts"
        else:
            charts.row("no chart: no points were recorded with this finding")
            cells[chart_col] = "no chart"
        if after:
            cells[after_col] = f"Charts row {r0}"
        log.row(*cells)
        for e in full["history"]:
            hist.row(full["ref"], fx.local(e["at"], ftz), e["who"], e.get("what") or e["action"],
                     fx.WORDS.get(e.get("from") or "", e.get("from")), fx.WORDS.get(e.get("to") or "", e.get("to")),
                     fx.says_text(e))
        for s in [first] + ([after] if after else []):
            for ser in s.get("series") or []:
                for t, v in zip(ser.get("t") or [], ser.get("v") or []):
                    if ev_rows >= MAX_EVIDENCE_ROWS:
                        break
                    evid.row(full["ref"], s.get("kind"), ser.get("dis"), ser.get("unit"),
                             fx.local(t / 1000, ftz, seconds=True),
                             v if v is not None else "gap")
                    ev_rows += 1
    if m["cut"]:
        log.row(f"stopped at {MAX_FINDINGS:,} findings: export one site or one state at a time for the rest", bold=True)
    if ev_rows >= MAX_EVIDENCE_ROWS:
        evid.row(f"stopped at {MAX_EVIDENCE_ROWS:,} rows: export one site at a time for the rest", bold=True)
    nj = Sheet("Not judged", [28, 34, 70, 22, 30])
    nj.row("Site", "Unit, rule or finding", "Reason and what is missing", "Since", "Code (unit_health.REASONS)",
           bold=True)
    for x in m["not_judged"]:
        nj.row(*x)
    if len(nj.rows) == 1:
        nj.row("all", "nothing", "every unit reporting and checked by a rule at the time of export",
               m["as_of"], "")
    cover = Sheet("Cover", [30, 90])
    cover.row("Findings log" + (" (PROVISIONAL)" if m["provisional"] else ""), bold=True)
    for k, v in m["cover"]:
        cover.row(k, v)
    return workbook([cover, log, charts, nj, evid, hist])


def register(app) -> None:
    from baler.single import access
    from baler.single.app import require, send_json

    @app.route("GET", "/findings/export.xlsx")
    def export(h, app, path, query, body):
        claims = require(h, app)
        if not claims:
            return
        state = (query.get("state") or ["all"])[0]
        if state not in ("all", "open", "closed"):
            send_json(h, 400, {"error": "state is all, open or closed"})
            return
        try:
            data, name = build(app, claims, (query.get("site") or [None])[0], state)
        except access.NotFound as exc:
            send_json(h, 404, {"error": str(exc)})
            return
        except Busy as exc:
            send_json(h, 503, {"error": str(exc)})
            return
        h.send_response(200)
        h._baler_sent = True
        h.send_header("Content-Type", "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet")
        ascii_name = "".join(c if (c.isascii() and c.isalnum()) or c in "-._" else "-" for c in name)
        h.send_header("Content-Disposition", f"attachment; filename=\"{ascii_name}\"; filename*=UTF-8''{quote(name)}")
        h.send_header("Content-Length", str(len(data)))
        h.send_header("Cache-Control", "no-store")
        h.send_header("X-Content-Type-Options", "nosniff")
        h.end_headers()
        h.wfile.write(data)
