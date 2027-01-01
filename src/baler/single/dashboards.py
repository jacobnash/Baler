"""
Dashboards and scheduled reports for single-node Baler.

A dashboard is a saved list of tiles and a scope. Anyone logged in can
open one (a link is `#dash/<id>`, with `?sites=` and `?range=` to look at
other sites or another period without changing it); admins and operators
assemble and save them from the UI with no code.

    scope:  {"sites": [site ids], "equips": [equip ids]}   (empty = the whole portfolio)
    range:  a span word the console's his_read takes: "today", "yesterday", "pastWeek" (the last 7 days, the default),
            "lastWeek" (the previous calendar week), "pastMonth", "lastMonth", "2026-12", "2026-12-01..2026-12-07"
    tiles:  {"type": "kpi",   "title", "name": <a kpi() name>, "fold": last|sum|mean|min|max, "rollup":
                              sum|mean|min|max}   the KPI page's own daily figures (baler.single.kpis), folded over
                              days and rolled up across sites the tile's way where that is a truthful statistic
                              (kpi_rollup.tile_setting), else as the KPI's calc says; without either, the KPI's own
            {"type": "chart", "title", "filter": <Haystack filter>, "interval": "1h",
                              "fold": mean|sum|min|max, "by": site|point}
            {"type": "table", "title", "filter", "columns": [tags]}
            {"type": "alarms","title"}
            {"type": "faults","title"}     fault hours and cost per rule and equip, per site (baler.single.faults)
            {"type": "energy","title"}     kWh, peak kW, cost and kWh/area per site, and the total (baler.single.energy)
            {"type": "function", "title", "fn": <saved function name>}

Every tile is portfolio-aware: the scope filters what it reads by siteRef
(and equipRef), a KPI tile shows a value per site and their roll-up, and a
chart can draw one line per site (the mean of its matching points).

A "function" tile is the escape hatch: any view defined in Python. It calls
the saved function `fn.<name>(sites=..., equips=..., range=...)`, and shows
what it returns: a time-indexed DataFrame as a chart, any other DataFrame
as a table, a number as a KPI. (SkySpark's views are Axon funcs returning
grids with chart/table hints; here it is the same idea with pandas.)

Viewers never send code. The tiles are computed by one fixed console
program (TEMPLATE below) in the console's worker; a tile's settings reach it
as data (`TILES`, `SITES`, ...), never pasted into code. Function tiles run
admin-saved functions, as a job does.

Reports: a dashboard with `report_schedule` ("daily 07:00", "every 1day",
the jobs syntax) and `report_to` (addresses) is emailed on that schedule as
HTML (tables, KPI values, charts as inline SVG) with a plain-text
alternative. The same page is at /dashboards/<id>/report, laid out for
printing, so "Save as PDF" in a browser gives the PDF. (Difference from
SkySpark, which renders PDFs on the server: Baler adds no PDF library.)

    GET  /dashboards                       GET /dashboards/<id>
    POST /dashboards {name, scope, range, tiles, report_schedule, report_to[, id]}  (admin, operator)
    DELETE /dashboards/<id>                (admin, operator)
    GET  /dashboards/<id>/data?sites=a,b&equips=..&range=..     the tiles' data (JSON)
    GET  /dashboards/<id>/report?sites=..&range=..               the printable HTML report
    GET  /dashboards/_/choices   /dashboards/_/kpis              what the pickers and builder offer
    POST /dashboards/<id>/send             email the report now (admin, operator)
"""

from __future__ import annotations

import contextvars
import html
import json
import logging
import re
import threading
import time
import uuid
from datetime import datetime, timezone

from baler.single import ranges, write_guard

log = logging.getLogger(__name__)

TILE_TYPES = ("kpi", "chart", "table", "alarms", "faults", "energy", "function")
FOLDS = ("last", "sum", "mean", "min", "max")
MAX_TILES = 24
EDITORS = ("admin", "operator")

# One program computes every tile of a dashboard. Its inputs are variables:
# TILES (the tiles' settings), SITES / EQUIPS (lists of ids, or None for all),
# RANGE (the word, for function tiles), RANGE_START/RANGE_END (what it resolved to, spanning every site)
# and SPANS (each site's own start and end, in its own zone).
# It returns a list, one result per tile, JSON all the way down.
TEMPLATE = r'''
import math
import re

def _num(v):
    try:
        v = float(v)
    except (TypeError, ValueError):
        return None
    return None if math.isnan(v) or math.isinf(v) else round(v, 4)

def _scope(df):
    if not len(df):
        return df
    if SITES is not None:
        df = df[df["siteRef"].isin(SITES)] if "siteRef" in df else df.iloc[0:0]
    if EQUIPS is not None:
        df = df[df["equipRef"].isin(EQUIPS)] if "equipRef" in df else df.iloc[0:0]
    return df

_sites = read_all("site")
SITE_DIS = dict(zip(_sites["id"], _sites["dis"] if "dis" in _sites else _sites["id"])) if len(_sites) else {}

def _his(pts):
    # the resolved instants, not the word: a word or bare dates would be read in each point's own zone, and a
    # derived point is in its series' zone (often UTC), so tiles side by side would cover different hours.
    # Each point is cut to its own site's range (SPANS): sites in several zones each keep their local days.
    ids = list(pts["id"])
    if not ids:
        return pd.DataFrame()
    his = his_read(ids, RANGE_START, RANGE_END)
    site_of = dict(zip(pts["id"], pts["siteRef"])) if "siteRef" in pts else {}
    for c in his.columns:
        span = SPANS.get(site_of.get(c))
        if span:
            his.loc[(his.index < pd.Timestamp(span[0])) | (his.index >= pd.Timestamp(span[1])), c] = float("nan")
    return his

def _marks_of(pts):
    # each point's marks as its record carries them (the one place they are decided: baler.single.history's
    # output_marks): a calc saved before the never-sum check (not_trusted), an output no calc computes now (retired);
    # and a KPI point's figure outside its KPI's 0 to 100 bound, as the console's read marks it (kpis.bounded_record:
    # not_trusted)
    out = {}
    for k, key in (("notTrusted", "not_trusted"), ("retired", "retired"), ("switchedOff", "switched_off"),
                   ("sharedBy", "shared_by"), ("mixedCaution", "caution")):
        if k in pts:
            for pid, v in zip(pts["id"], pts[k]):
                if isinstance(v, str) and v:
                    out.setdefault(pid, {})[key] = v
    return out

def _fold(s, how):
    s = s.dropna()
    if not len(s):
        return None
    return _num(s.iloc[-1] if how == "last" else getattr(s.astype(float), how)())

def _zone(sites):
    # the zone a chart of these sites' points is drawn in: theirs when they share one (#473). The site's, not a
    # tz tag of a point's own: its days are cut at the site's midnight (_his), so they are drawn on that clock (#607)
    zones = {ZONES.get(s) for s in sites}
    return zones.pop() if len(zones) == 1 else None

def _chart(df, labels=None):
    df = df.dropna(how="all")
    return {"kind": "chart", "ts": [t.isoformat() for t in df.index],
            "series": [{"name": str((labels or {}).get(c, c)), "values": [_num(v) for v in df[c].tolist()]}
                       for c in df.columns]}

def _table(df, limit=500):
    df = df.head(limit)
    return {"kind": "table", "columns": [str(c) for c in df.columns],
            "rows": [[_num(v) if isinstance(v, (int, float)) and not isinstance(v, bool) else
                      (v if isinstance(v, (str, bool)) or v is None else str(v)) for v in row]
                     for row in df.itertuples(index=False)]}

def _kpi(t):
    # its members as the one membership has them (KPI_MEMBERS, from baler.single.kpis.membership, data): a point
    # no calc computes now (retired) isn't one
    ids = KPI_MEMBERS.get(t["name"], [])
    pts = _scope(read_all(" or ".join(f"id==@{i}" for i in ids)) if ids else read_all("kpi and point and not point"))
    if not len(pts):  # every site in scope has no figure (a KPI whose only points are left out has none): each said
        return {"kind": "kpi", "rows": [], "total": None, "unit": None,
                "no_figure": sorted(str(SITE_DIS.get(sid, sid)) for sid in (SITES if SITES is not None else list(SITE_DIS)))
                if EQUIPS is None else []}
    his = _his(pts)
    unit = pts["unit"].dropna().iloc[0] if "unit" in pts and pts["unit"].notna().any() else None
    # a % (a temperature, a pressure) is never added up across a site's points or across sites: averaged, and said
    # (acceptance run 2). NOT_ADDED_UNITS comes in as data, from baler.single.calcs.not_added
    notes = []
    unit = unit if isinstance(unit, str) and unit else None
    how = t.get("rollup") or ("mean" if unit in NOT_ADDED_UNITS else "sum")
    if how == "sum" and unit in NOT_ADDED_UNITS:
        how = "mean"
        notes.append(f"{unit or 'no-unit'} figures aren't added up: averaged, though the tile says sum")
    fold = t.get("fold") or "last"
    if fold == "sum" and unit in NOT_ADDED_UNITS:  # nor over days: 70 % on each of 3 days is not 210 %
        fold = "mean"
        notes.append(f"{unit or 'no-unit'} figures aren't added up over days: each site's days averaged, though the "
                     "tile folds by sum")
    note = "; ".join(notes) or None

    def _roll(vals):
        if not vals:
            return None
        return _num(sum(vals) / len(vals) if how == "mean" else min(vals) if how == "min"
                    else max(vals) if how == "max" else sum(vals))

    # one row per site: a site with several KPI points (one per equip, or several calcs of one name) folds them
    # with the tile's roll-up first, so no site is listed twice and the portfolio counts each site once
    per: dict = {}
    distrust: dict = {}
    marks = _marks_of(pts)
    for _, p in pts.iterrows():
        v = _fold(his[p["id"]], fold) if p["id"] in his else None
        owner = p.get("siteRef") if isinstance(p.get("siteRef"), str) else p.get("equipRef")
        per.setdefault(owner, []).append(v)
        why = marks.get(p["id"], {}).get("not_trusted")
        if why:
            distrust.setdefault(owner, why)
    rows = [{"site": o, "dis": SITE_DIS.get(o, o), "value": _roll([v for v in vs if v is not None]), "points": len(vs),
             **({"not_trusted": distrust[o]} if o in distrust else {})}
            for o, vs in per.items()]
    # sites in scope with no such KPI are named apart (no_figure), not dropped silently; rows stay one per site
    # that has the KPI, as the marks and the KPI views have them
    no_figure = sorted(str(SITE_DIS.get(sid, sid)) for sid in (SITES if SITES is not None else list(SITE_DIS))
                       if sid not in per) if EQUIPS is None else []
    # a row not trusted is shown with its stored figure and the mark, and left out of the total
    total = _roll([r["value"] for r in rows if r["value"] is not None and "not_trusted" not in r])
    rows.sort(key=lambda r: str(r["dis"]))
    nt = sorted({r["not_trusted"] for r in rows if "not_trusted" in r})
    return {"kind": "kpi", "rows": rows, "total": total, "rollup": how, "rollup_note": note, "unit": unit,
            "counted": sum(1 for r in rows if r["value"] is not None and "not_trusted" not in r), "no_figure": no_figure,
            **({"not_trusted": nt} if nt else {})}

def _chart_tile(t):
    pts = _scope(read_all(t["filter"]))
    pts = pts[pts["his"] == True] if "his" in pts else pts.iloc[0:0]  # noqa: E712
    pts = pts.head(200)
    his = _his(pts)
    if not len(his.columns):
        return {"kind": "chart", "ts": [], "series": []}
    fold, note = t.get("fold") or "mean", None
    if fold == "sum":  # the one never-sum check (calcs.may_sum), as a KPI tile and a calc have it (review of fbe78e4, M4)
        us = [u if isinstance(u, str) and u else None for u in (pts["unit"] if "unit" in pts else [None] * len(pts))]
        bad = sorted({str(u) if u else "no unit" for u in us if u in NOT_ADDED_UNITS or (u is None and None in NOT_ADDED_UNITS)})
        if bad:
            fold = "mean"
            note = f"{', '.join(bad)} figures aren't added up: averaged in each interval, though the tile folds by sum"
    his = his.apply(pd.to_numeric, errors="coerce")
    # a value its KPI's bound refuses reads as inf (the read, for a chart tile): never a figure, and the interval
    # that holds one has none, for the point and for its site, as the KPI page gives the site none (#412). A point
    # with no data in an interval is not a refusal: its site is averaged over the others there, as the page does
    bad = his.apply(np.isinf)
    interval = t.get("interval") or "1h"
    his = rollup(his.mask(bad), interval, fold)
    gone = (rollup(bad.astype(float).where(bad), interval, "max").reindex(index=his.index, columns=his.columns)
            .fillna(0) > 0) if bad.values.any() else None
    if (t.get("by") or "site") == "site" and "siteRef" in pts:
        site_of = dict(zip(pts["id"], pts["siteRef"]))
        his = his.T.groupby(lambda c: site_of.get(c)).mean().T
        if gone is not None:
            his = his.mask(gone.T.groupby(lambda c: site_of.get(c)).max().T.reindex(index=his.index, columns=his.columns).fillna(False).astype(bool))
        marks = {}
        for pid, m in _marks_of(pts).items():
            for key, why in m.items():
                marks.setdefault(SITE_DIS.get(site_of.get(pid), site_of.get(pid)), {}).setdefault(key, why)
        return _marked({**_chart(his, SITE_DIS), "tz": _zone(his.columns), "fold": fold, "rollup_note": note}, marks)
    if gone is not None:
        his = his.mask(gone)
    labels = _labels(pts)
    site_of = dict(zip(pts["id"], pts["siteRef"])) if "siteRef" in pts else {}
    his = his.iloc[:, :20]
    marks = {labels.get(pid, pid): m for pid, m in _marks_of(pts).items()}
    return _marked({**_chart(his, labels), "tz": _zone(site_of.get(c) for c in his.columns), "fold": fold,
                    "rollup_note": note}, marks)

def _labels(pts):
    # each point's series label: its name, and where names repeat (a KPI's points all carry the KPI's name), its
    # equip's or site's too, so each series, and its marks, are its own (#412)
    dis = dict(zip(pts["id"], pts["dis"] if "dis" in pts else pts["id"]))
    if len(set(dis.values())) == len(dis):
        return dis
    eqs = read_all("equip")
    eq_dis = dict(zip(eqs["id"], eqs["dis"] if "dis" in eqs else eqs["id"])) if len(eqs) else {}
    out = {}
    for _, p in pts.iterrows():
        own = p.get("equipRef") if isinstance(p.get("equipRef"), str) else p.get("siteRef")
        where = eq_dis.get(own) or SITE_DIS.get(own) or own
        out[p["id"]] = f"{dis[p['id']]} · {where}" if isinstance(where, str) and where else str(p["id"])
    if len(set(out.values())) < len(out):
        out = {pid: f"{v} ({pid})" for pid, v in out.items()}
    return out

def _marked(c, marks):
    # a series with a point not trusted (a calc saved before the never-sum check) or retired carries the mark
    for sr in c["series"]:
        sr.update(marks.get(sr["name"], {}))
    for key in ("not_trusted", "retired", "switched_off", "shared_by", "caution"):
        said = sorted({sr[key] for sr in c["series"] if sr.get(key)})
        if said:
            c[key] = said
    return c

def _table_tile(t):
    recs = _scope(read_all(t["filter"]))
    cols = [c for c in (t.get("columns") or ["dis"]) if c in recs.columns]
    out = recs[cols].copy() if cols else recs[["id"]]
    for c in ("siteRef", "equipRef"):
        if c in out:
            out[c] = out[c].map(lambda v: SITE_DIS.get(v, v))
    tb = _table(out)
    # a row of a point not trusted or retired says so, in a column of its own, whatever columns were asked for
    marks = _marks_of(recs.head(500)) if len(recs) else {}
    if marks:
        ids = list(recs["id"].head(500))
        tb["columns"].append("marks")
        for row, pid in zip(tb["rows"], ids):
            m = marks.get(pid, {})
            row.append("; ".join(m[k] for k in ("not_trusted", "retired", "switched_off", "shared_by", "caution") if k in m) or None)
        for key in ("not_trusted", "retired", "switched_off", "shared_by", "caution"):
            tb[key] = sorted({m[key] for m in marks.values() if key in m})
    return tb

def _function_tile(t):
    f = getattr(fn, t["fn"], None)
    if f is None:
        raise NameError(f"no saved function {t['fn']!r}")
    v = f(sites=SITES, equips=EQUIPS, range=RANGE)
    if isinstance(v, pd.Series):
        v = v.to_frame(v.name or "value")
    if isinstance(v, pd.DataFrame):
        if isinstance(v.index, pd.DatetimeIndex):
            return _chart(v.apply(pd.to_numeric, errors="coerce"))
        return _table(v.reset_index() if v.index.name else v)
    if isinstance(v, dict) and v.get("kind") in ("kpi", "chart", "table"):
        return v
    return {"kind": "kpi", "rows": [], "total": _num(v), "unit": None}

_DO = {"kpi": _kpi, "chart": _chart_tile, "table": _table_tile, "function": _function_tile}
result = []
for _i, t in enumerate(TILES):
    try:
        # what this tile reads, and its marks, are this tile's (Console.run: tile_marks). A chart, table or
        # function tile reads KPI points under their KPI's bound; a KPI tile reads them as stored: its figures are
        # made from the KPI views' own (_kpi_marks): what it folds here is never shown as the tile's figure
        __tile__(_i, t["type"] == "kpi", t["type"] == "chart")
        result.append(_DO[t["type"]](t) if t["type"] in _DO else {"kind": t["type"]})
    except Exception as exc:
        result.append({"kind": "error", "error": f"{type(exc).__name__}: {exc}"})
result
'''


# ------------------------------------------------------------------ store

def _clean_tile(t: dict) -> dict:
    if not isinstance(t, dict) or t.get("type") not in TILE_TYPES:
        raise ValueError(f"a tile's type is one of {', '.join(TILE_TYPES)}")
    out = {"type": t["type"], "title": str(t.get("title") or "").strip()[:120]}
    kind = t["type"]
    if kind == "kpi":
        if not str(t.get("name") or "").strip():
            raise ValueError("a KPI tile needs the KPI's name")
        out["name"] = str(t["name"]).strip()
        # nothing is defaulted: without a setting the tile shows the KPI's own figure; one it carries is honoured
        # where kpi_rollup.tile_setting allows it, and said where it doesn't (#412)
        if t.get("fold") in FOLDS:
            out["fold"] = t["fold"]
        if t.get("rollup") in ("sum", "mean", "min", "max"):
            out["rollup"] = t["rollup"]
    elif kind in ("chart", "table"):
        if not str(t.get("filter") or "").strip():
            raise ValueError(f"a {kind} tile needs a filter")
        out["filter"] = str(t["filter"]).strip()
        if kind == "chart":
            iv = str(t.get("interval") or "1h").strip()
            if not re.match(r"^\d+(min|h|D|day)$", iv):
                raise ValueError('a chart interval is like "15min", "1h" or "1day"')
            out["interval"] = iv
            out["fold"] = t.get("fold") if t.get("fold") in ("mean", "sum", "min", "max") else "mean"
            out["by"] = "point" if t.get("by") == "point" else "site"
        else:
            cols = t.get("columns") or ["dis"]
            if isinstance(cols, str):
                cols = [c.strip() for c in cols.split(",")]
            out["columns"] = [str(c) for c in cols if str(c).strip()][:20]
    elif kind == "function":
        if not re.match(r"^[A-Za-z_][A-Za-z0-9_]*$", str(t.get("fn") or "")):
            raise ValueError("a function tile needs a saved function's name")
        out["fn"] = t["fn"]
    return out


def _clean_scope(s) -> dict:
    s = s if isinstance(s, dict) else {}
    return {k: [str(x) for x in (s.get(k) or []) if str(x).strip()] for k in ("sites", "equips")}


_COLS = ("id", "name", "scope", "tiles", "range", "created_at", "created_by", "updated_at", "report_schedule",
         "report_to", "next_report", "last_report", "last_report_error")


def dashboards(app) -> list[dict]:
    with app.pool.connection() as conn:
        rows = conn.execute(f"SELECT {', '.join(_COLS)} FROM dashboards ORDER BY name").fetchall()
    out = []
    for r in rows:
        d = dict(zip(_COLS, r))
        d["scope"], d["tiles"] = json.loads(d["scope"]), json.loads(d["tiles"])
        out.append(d)
    return out


def get(app, did: str) -> dict | None:
    return next((d for d in dashboards(app) if d["id"] == did), None)


def save(app, req: dict, user: str | None) -> dict:
    from baler.single import jobs

    name = str(req.get("name") or "").strip()
    if not name:
        raise ValueError("a dashboard needs a name")
    tiles = req.get("tiles") or []
    if not isinstance(tiles, list) or len(tiles) > MAX_TILES:
        raise ValueError(f"tiles is a list of at most {MAX_TILES}")
    tiles = [_clean_tile(t) for t in tiles]
    scope = _clean_scope(req.get("scope"))
    rng = str(req.get("range") or "pastWeek").strip()
    sched = str(req.get("report_schedule") or "").strip() or None
    to = req.get("report_to") or ""
    to = ", ".join(a.strip() for a in (to.split(",") if isinstance(to, str) else to) if str(a).strip()) or None
    if sched:
        jobs.parse_schedule(sched)
        if not to:
            raise ValueError("a scheduled report needs report_to (email addresses)")
    if to and any("@" not in a or "\n" in a for a in to.split(", ")):
        raise ValueError("report_to is a list of email addresses")
    did = str(req.get("id") or uuid.uuid4())
    now = time.time()
    with app.pool.connection() as conn, conn.transaction():
        old = conn.execute("SELECT report_schedule, next_report FROM dashboards WHERE id = ?", (did,)).fetchone()
        nxt = (old[1] if old and old[0] == sched and old[1] else jobs.next_due(sched, now)) if sched else None
        vals = (name, json.dumps(scope), json.dumps(tiles), rng, now, sched, to, nxt)
        if old:
            conn.execute("UPDATE dashboards SET name = ?, scope = ?, tiles = ?, range = ?, updated_at = ?, "
                         "report_schedule = ?, report_to = ?, next_report = ? WHERE id = ?", (*vals, did))
        else:
            conn.execute("INSERT INTO dashboards (name, scope, tiles, range, updated_at, report_schedule, report_to, "
                         "next_report, id, created_at, created_by) VALUES (?,?,?,?,?,?,?,?,?,?,?)",
                         (*vals, did, now, user))
    return get(app, did)


def delete(app, did: str) -> bool:
    with app.pool.connection() as conn, conn.transaction():
        return conn.execute("DELETE FROM dashboards WHERE id = ?", (did,)).rowcount > 0


# ------------------------------------------------------------------ computing a view

def _uncosted(tot: dict) -> str:
    """QA B8: what a fault cost total leaves out."""
    n = tot.get("faults_not_costed") or 0
    p = tot.get("faults_partly_costed") or 0
    return ((f" (excludes {_fmt(tot.get('hours_not_costed'))} h of {n} fault{'s' if n != 1 else ''} not costed)" if n else "")
            + (f" ({tot['cost_ranges_says']})" if tot.get("cost_ranges_says") else "")  # #476 review M5
            + (f" (provisional: {p} fault{'s are' if p != 1 else ' is'} partly costed, a rate is missing from the tariff)"
               if p else ""))


def _fault_hours(r: dict, h: str = ""):
    """#476 review M3: the hours beside a cost are the hours it prices, of the hours in fault, where they differ
    (`h`: the unit after each number, for the text report)."""
    if r.get("hours_priced") is not None and r["hours_priced"] != r["hours"]:
        return f"{_fmt(r['hours_priced'])}{h} priced of {_fmt(r['hours'])}{h} in fault"
    return f"{_fmt(r['hours'])}{h}" if h else r["hours"]


def _hs_text(reason: str) -> str:
    from baler.single.health_safety import text

    return text(reason)


def _data_quality_lines(d: dict) -> list[str]:
    """A backfill's flatlines, as on the fault page: one note per rule, never dropped (round-3 review)."""
    return [f"Data quality ({n['rule']}): {n['says']}" for n in d.get("data_quality") or []]


def _not_judged_lines(d: dict) -> list[str]:
    """Rule-engine audit G6: equipment the rules could not judge now, and how many were judged clean."""
    def units(key):
        return ([f"{e['equip_dis']}{' (' + e['site_dis'] + ')' if e.get('site_dis') else ''}: "
                 + "; ".join(_hs_text(x["reason"]) for x in e["not_judged"]) for e in d.get(key) or []]
                + ([f"and {d[key + '_more']} more not judged"] if d.get(key + "_more") else []))
    out = units("not_judged")
    if d.get("partly_judged"):
        out += [d["partly_judged_says"], *units("partly_judged")]
    if d.get("points_not_judged"):
        out.insert(0, f"{d['points_not_judged']} point{'s' if d['points_not_judged'] != 1 else ''} not judged: "
                      "faults there are unknown, not absent")
    out += [f"{e['equip_dis']}{' (' + e['site_dis'] + ')' if e.get('site_dis') else ''}: "
            + "; ".join(x["reason"] for x in e["not_applicable"]) for e in d.get("not_applicable") or []]
    if d.get("judged_clean"):
        out.append(f"Judged, no fault: {d['judged_clean']} equipment")
    if d.get("units_words"):  # #466: the units as Today counts them
        out.append(f"Units: {d['units_words']}")
    return out


def _money(tot: dict) -> str:
    """A cost total; in several currencies each on its own, never added (QA B11)."""
    by = tot.get("cost_by_currency")
    if by:
        return "; ".join(f"{_fmt(x['cost'] if isinstance(x, dict) else x)} {c}" for c, x in by.items())
    return f"{_fmt(tot.get('cost'))} {tot.get('currency') or ''}".strip()


def _dd(r: dict, k: str) -> str:
    """A site's heating or cooling degree days with their unit (°F·day, °C·day): sites in several jurisdictions
    share the column, so each figure says which (round-3 review); where the base is unknown, why, never a blank."""
    if r.get("dd_not_judged"):
        return _hs_text(r["dd_not_judged"])
    if r.get(k) is None:
        return "–"
    return " ".join(x for x in (_fmt(r[k]), r.get("degree_day_unit"), f"({r['weather_kind']} weather)" if r.get("weather_kind") else "") if x)


def _fault_cost(r: dict):
    if r.get("finding_class") == "health and safety":  # never "not costed": no savings line at all
        return "health and safety"
    if r.get("cost") is None and r.get("cost_range"):  # #476: hours with no occupancy data: a range, never one figure
        lo, hi = r["cost_range"]
        return (f"{lo:,.2f} to {hi:,.2f} {r.get('currency') or ''}".rstrip()
                + f" ({_fmt(r.get('hours_unknown'))} h with no occupancy data)")
    return "not costed" if r.get("cost") is None else r["cost"]


def _cost_head(tot: dict) -> str:
    cur = tot.get("currency")
    return f"Cost ({cur})" if cur and cur != "mixed" else "Cost"


def _cost_cell(r: dict, tot: dict):
    """In a mixed-currency table each cost carries its own currency. A cost counted under another fault says so,
    never 0.00 (review M7); one missing a stream says partial (M6); none is "not costed"."""
    if r.get("finding_class") == "health and safety":  # no cost, no savings, no "not costed" (health_safety)
        return "health and safety"
    if r.get("cost_counted_elsewhere"):
        return f"counted under {', '.join(r.get('cost_shared_with') or [])}"
    out = f"{_fmt(r['cost'])} {r.get('currency') or ''}".strip() if tot.get("currency") == "mixed" else r.get("cost")
    return f"{_fmt(out) if isinstance(out, float) else out} (partial)" if r.get("partial") else out


NOT_JUDGED = ("not_judged", "not_reporting")  # the states "n of m units not judged" counts (unit_health.caveat)


def _decided_line(d: dict | None, open_: bool) -> str | None:
    """#469: a fault row's decision; a false finding's "the rule still flags it" only while its period is open."""
    from baler.single import findings

    if not d or not d.get("line"):
        return None
    return d["line"] + (findings.FLAGS if d.get("set_aside") and open_ else "")


def _faults_tile(app, sites: list | None, equips: list | None, rng: str, accepted: bool = False) -> dict:
    """`accepted` (#469): the faults closed as won't fix in the hours and cost; by default left out, and said."""
    from baler.single import access, faults, findings, unit_health

    f = faults.history(app, rng, sites, equips, accepted=accepted)
    shown = f["rows"][:50]
    # #469: a person's decision on the finding of a row (snoozed until when; won't fix, with its reason), on the row
    said = findings.decided_by_fault(app, {(r["rule_id"], access.to_uri(f"@{r['equip']}")) for r in shown
                                           if r.get("rule_id") and r.get("equip")})
    return {"kind": "faults", "totals": f["totals"], "by_site": f["by_site"], "range": rng, "resolved": f["resolved"],
            "accepted": f["accepted"],
            "rows": [{**{k: r.get(k) for k in ("rule", "equip_dis", "site_dis", "hours", "cost", "occurrences", "open",
                                               "evidence", "currency", "cost_per_hour", "cost_basis", "not_costed",
                                               "partial", "cost_shared_with", "cost_shared_hours",
                                               "cost_counted_elsewhere", "cost_below_cent", "cost_range",
                                               "hours_priced", "hours_unknown", "cost_parts", "schedule",
                                               "finding_class", "accepted")},
                      "decided": _decided_line(said.get((r.get("rule_id"), access.to_uri(f"@{r['equip']}"))
                                                        if r.get("equip") else None), r.get("open"))}
                     for r in shown],
            # equipment a rule couldn't judge now, and how many are healthy (Today's count): not judged is not clean
            "not_judged": [{k: e[k] for k in ("equip", "equip_dis", "site_dis", "state", "says")}
                           | {"not_judged": e["not_judged"] or [{"reason": re.sub("^Not judged: ", "", e["health_words"])}]}
                           for e in f["judgement"]["equips"] if e["not_judged"] or e["state"] in NOT_JUDGED],
            # #466: the units as Today counts them (unit_health: one answer)
            "units": f["judgement"]["units"], "fully_checked": f["judgement"]["fully_checked"],
            "units_words": unit_health.census_words(f["judgement"]["units"], f["judgement"]["fully_checked"]),
            # a backfill's flatlines: one data-quality note each rule, not rows (faults.BACKFILL_NOTE_ONLY)
            "data_quality": f.get("data_quality") or [],
            # a rule not applicable to a unit (an optional component it doesn't have): apart from not judged
            "not_applicable": [{k: e[k] for k in ("equip_dis", "site_dis", "not_applicable")}
                               for e in f["judgement"]["equips"] if e.get("not_applicable")][:50],
            "judged_clean": f["judgement"]["units"].get("healthy", 0), "points_not_judged": f["judgement"]["points_not_judged"],
            "sites_not_judged": [{"site_dis": s["site_dis"], "points_not_judged": s["points_not_judged"]}
                                 for s in f["judgement"]["by_site"].values() if s.get("points_not_judged")]}


def _alarms_tile(app, sites: list | None, equips: list | None, rng: str | None = None) -> dict:
    from baler.single import alarms

    rows = [a for a in alarms.list_alarms(app, "open") if a.get("cleared_at") is None]
    dis = {}
    if rows:
        import openhay as oh

        refs = list(dict.fromkeys(a["point_ref"] for a in rows))
        recs = app.backend.read_ids([oh.Ref(r) for r in refs]) if refs else []
        owner = {}
        for rec in recs:
            if rec:
                s, e = rec.get("siteRef"), rec.get("equipRef")
                owner[rec["id"].id] = (getattr(s, "id", None), getattr(e, "id", None))
        dis = {r["id"].id: str(r.get("dis") or r["id"].id) for r in app.backend.read_filter("site", None)}
        rows = [a for a in rows if (sites is None or owner.get(a["point_ref"], (None, None))[0] in sites)
                and (equips is None or owner.get(a["point_ref"], (None, None))[1] in equips)]
    # #469: a fault closed as won't fix is not an open warning: counted apart, and its row says what was decided
    accepted = sum(a["accepted"] for a in rows)
    aside = sum(a["set_aside"] for a in rows)  # closed as false findings: not open either, and not "accepted"
    return {"kind": "alarms", "open": len(rows) - accepted - aside, "accepted": accepted, "set_aside": aside,
            "rows": [{"site": dis.get((owner.get(a["point_ref"]) or (None,))[0]), "point": a["point_dis"],
                      "rule": a["rule_name"], "message": a["message"],
                      "severity": a["severity"], "opened_at": a["opened_at"], "accepted": a["accepted"],
                      "set_aside": a["set_aside"],
                      "decided": (a.get("decided") or {}).get("line"),
                      "acked": a["acked_at"] is not None} for a in rows[:200]]}


def _energy_tile(app, sites: list | None, equips: list | None, rng: str) -> dict:
    from baler.single import energy

    e = energy.summary(app, rng, sites)
    return {"kind": "energy", "totals": e["totals"], "range": rng, "resolved": e["resolved"],
            "sites": [{k: r.get(k) for k in ("dis", "kwh", "peak_kw", "peak_at", "cost", "currency", "kwh_per_area", "kwh_per_area_unit", "hdd",
                                             "cdd", "degree_day_unit", "dd_not_judged", "weather_kind", "doubtful", "doubtful_reason",
                                             "cost_note", "cost_includes")}
                      for r in e["sites"]]}


def _match_not_judged(r: dict) -> dict:
    """A faults tile's units in two lists (#496): "not_judged", each unit the NOT JUDGED line counts, by its state, so
    its count is the list's; and "partly_judged", the others some rule could not check. At most 50 of each are named."""
    whole = [e for e in r["not_judged"] if e["state"] in NOT_JUDGED]
    part = [e for e in r["not_judged"] if e["state"] not in NOT_JUDGED]
    n = len(part)
    out = {**r, "not_judged": whole[:50], "partly_judged": part[:50]}
    out |= {f"{k}_more": len(v) - 50 for k, v in (("not_judged", whole), ("partly_judged", part)) if len(v) > 50}
    if n:
        out["partly_judged_says"] = (f"{n} {'other ' if whole else ''}unit{'s' if n != 1 else ''} had a rule that could not "
                                     f"check {'them' if n != 1 else 'it'} as of now; only what that rule would have found "
                                     "is missing:")
    return out


def _scope_says(t: dict, r: dict, equips: list | None) -> str | None:
    """What a tile does not follow of the page's period, sites and equipment (#496), in words; None when it follows
    them all. (A KPI tile says its own: EQUIPS_NOT_USED.)"""
    if r.get("kind") == "error":
        return None
    if t["type"] == "alarms":
        return ("This tile doesn't follow the period: it lists the alarms open when this was generated, whenever they "
                "opened.")
    if t["type"] == "table":
        return "This tile doesn't follow the period: it lists the records as they were when this was generated."
    if t["type"] == "faults" and (r.get("not_judged") or r.get("partly_judged") or r.get("units_not_judged")):
        return "The faults follow the period. What couldn't be judged is as of when this was generated."
    if t["type"] == "energy" and equips:
        return "This tile doesn't follow the equipment chosen: it shows each site's whole use."
    if t["type"] == "function":
        return ("A saved function makes this tile. It is given the period, sites and equipment chosen, and may not "
                "use them all.")
    return None


SERVER_TILES = {"alarms": _alarms_tile, "faults": _faults_tile, "energy": _energy_tile}


def view(app, d: dict, sites: list | None = None, equips: list | None = None, rng: str | None = None,
         sc=None, hide_rates: bool = False, accepted: bool = False) -> dict:
    """Every tile's data for dashboard `d`, for the given scope (default:
    the dashboard's own; an empty list means the whole portfolio). `sc`: a site-limited caller's
    (baler.single.access.SiteScope): the scope is narrowed to their sites (access.NotFound for one outside
    them), function tiles (admin code, which needn't honour a site list) aren't run, and the pickers offer
    their sites only."""
    from baler.single import access

    if sites is None:
        sites = d["scope"].get("sites") or []
    if equips is None:
        equips = d["scope"].get("equips") or []
    if access.limited(sc):
        sites = access.narrow_sites(sc, sites or None)
        equips = access.narrow_records(sc, equips or None) or []
        held = [i for i, t in enumerate(d["tiles"]) if t["type"] == "function"]
        if held:
            got = view(app, {**d, "tiles": [t for t in d["tiles"] if t["type"] != "function"]}, sites, equips, rng, sc,
                       hide_rates, accepted)
            rest = iter(got["tiles"])
            got["tiles"] = [{**t, "data": {"kind": "error", "error": access.REFUSED_MESSAGE}}
                            if i in held else next(rest) for i, t in enumerate(d["tiles"])]
            return got
    rng = rng or d["range"]
    s_arg, e_arg = (sites or None), (equips or None)
    # one resolution for every tile (QA B5): the tiles read the same dates, in the sites' zone, and the
    # page shows them. Server tiles resolve the same words for the same sites through the same function.
    resolved = ranges.resolve_sites(app, rng, s_arg)
    spans = {sid: [datetime.fromtimestamp(x["start"], timezone.utc).isoformat(),
                   datetime.fromtimestamp(x["end"], timezone.utc).isoformat()] for sid, x in resolved["sites"].items()}
    tiles = d["tiles"]
    results: list = []
    if any(t["type"] not in SERVER_TILES for t in tiles):
        from baler.single import history

        same = ranges.clocks({x["tz"] for x in resolved["sites"].values()})
        with history.own(f"report {d.get('id') or d.get('name')}"):  # a scheduled report's writes are the report's
            res = app.console.run("import json\n" + TEMPLATE, None, variables={
                "TILES": tiles, "SITES": s_arg, "EQUIPS": e_arg, "RANGE": rng, "NOT_ADDED_UNITS": _not_added_units(app),
                "KPI_MEMBERS": _kpi_members(app, tiles),
                "RANGE_START": datetime.fromtimestamp(resolved["start"], timezone.utc).isoformat(),
                "RANGE_END": datetime.fromtimestamp(resolved["end"], timezone.utc).isoformat(), "SPANS": spans,
                "ZONES": {sid: same[x["tz"]] for sid, x in resolved["sites"].items()}})
        if not res.get("ok"):
            results = [{"kind": "error", "error": res.get("error") or "failed"} for _ in tiles]
        else:
            results = res.get("value") or []
            if isinstance(results, str):  # not JSON-able: the template broke its own promise
                results = [{"kind": "error", "error": "unexpected result"} for _ in tiles]
            else:  # the ONE place a console result becomes a tile value: it carries the marks of what the tile read
                tm = res.get("tile_marks") or {}
                if access.limited(sc):  # marks are a tile's only for the points its viewer may read
                    tm = {i: {pid: m for pid, m in ms.items() if sc.allows(access.to_uri(pid))} for i, ms in tm.items()}
                results = [_carry_marks(r, tm.get(str(i))) for i, r in enumerate(results)]
                used = set(res.get("tile_used") or [])
                # a function tile whose every point read was left out (a mixed history, Baler#414) has nothing to
                # compute from: no figure ("–") whatever the function, beside the LEFT OUT note; never the 0 of an
                # empty sum or count, nor the error of an empty series
                results = [{"kind": "kpi", "rows": [], "total": None, "unit": None, "shared_by": r["shared_by"]}
                           if t["type"] == "function" and isinstance(r, dict) and r.get("shared_by")
                           and str(i) not in used else r for i, (t, r) in enumerate(zip(tiles, results))]
    else:
        results = [{} for _ in tiles]
    out = []
    ch = choices(app, sc)
    caveat: list = []  # #403: open alarms and fault hours count only what rules found: units not judged, said

    def not_judged():
        if not caveat:
            from baler.single import unit_health

            try:
                caveat.append(unit_health.caveat(app, s_arg, e_arg, time.time()))
            except Exception as exc:  # noqa: BLE001 - unreadable is not judged, never left unsaid
                caveat.append({"words": f"whether the units in scope are judged can't be read ({type(exc).__name__}: "
                                        f"{exc}): what rules would have found may be missing here"})
        return caveat[0]

    for t, r in zip(tiles, results):
        if t["type"] in SERVER_TILES:
            try:
                r = SERVER_TILES[t["type"]](app, s_arg, e_arg, rng, **({"accepted": accepted}
                                                                       if t["type"] == "faults" else {}))
            except Exception as exc:  # noqa: BLE001 - one tile's failure stays in that tile
                r = {"kind": "error", "error": f"{type(exc).__name__}: {exc}"}
        if isinstance(r, dict) and r.get("kind") in ("alarms", "faults") and not_judged():
            r = {**r, "units_not_judged": not_judged()}  # (not "not_judged": the faults tile's list of equipment)
        if isinstance(r, dict) and r.get("kind") == "faults":
            r = _match_not_judged(r)
        if isinstance(r, dict) and _scope_says(t, r, e_arg):
            r = {**r, "scope_says": _scope_says(t, r, e_arg)}
        if t["type"] == "kpi" and isinstance(r, dict) and r.get("kind") == "kpi":
            try:
                r = _kpi_marks(app, t, r, rng, s_arg)
            except Exception:  # one tile's failure stays in that tile: the dashboard, report and email go on
                log.exception("dashboard %s: KPI tile %r could not be computed", d.get("id"), t.get("name"))
                r = {"kind": "error", "error": KPI_TILE_FAILED}
            if e_arg:  # the KPI is its sites': an equip filter doesn't make another figure of it, and the tile says so
                r = {**r, "rollup_note": " ".join(x for x in (r.get("rollup_note"), EQUIPS_NOT_USED) if x)}
        if hide_rates:  # energy.redact: costs without the rates, charges or basis that give them away
            from baler.single import energy

            r = energy.redact(r)
        out.append({**t, "data": r})
    v = {"id": d["id"], "name": d["name"], "range": rng, "resolved": resolved, "scope": {"sites": sites, "equips": equips},
         "accepted": accepted,
         "generated_at": datetime.now(timezone.utc).isoformat(), "tiles": out, "choices": ch}
    v["provisional"] = provisional(v)  # the report's stamp, shown on the page too
    return v


def _carry_marks(r, marks: dict | None):
    """A tile's value with the marks of the calc outputs its program read (Console.run collects them, from
    history.output_marks): not_trusted, retired, switched_off, each a sorted list of why, beside any the tile made
    itself. Any kind: a function tile's bare total over an untrusted output is marked as a KPI tile's row is
    (review 7 of 12b4e6d, HIGH-B), and the report text, HTML and email built from the tiles show it."""
    if not marks or not isinstance(r, dict):
        return r
    out = dict(r)
    for k, key in (("notTrusted", "not_trusted"), ("retired", "retired"), ("switchedOff", "switched_off"),
                   ("sharedBy", "shared_by"), ("mixedCaution", "caution")):
        said = {m[k] for m in marks.values() if isinstance(m.get(k), str)}
        if said:
            have = out.get(key)
            out[key] = sorted(said | set(have if isinstance(have, list) else [have] if have else []))
    return out


def _kpi_members(app, tiles) -> dict:
    """{KPI name: its members' ids} for the KPI tiles, from the one membership (kpis.membership), as data."""
    from baler.single import kpis

    want = {t.get("name") for t in tiles if t.get("type") == "kpi"}
    if not want:
        return {}
    return {n: [str(r["id"].id) for r in rs] for n, rs in kpis.membership(app).items() if n in want}


def _not_added_units(app) -> list:
    """The units of history points whose figures are never added up (calcs.may_sum, the one never-sum check: a %, a
    temperature, kW, a unit it doesn't know), as data for the tile program; None among them for no unit."""
    from baler.single import kpi_rollup

    us = {r.get("unit") if isinstance(r.get("unit"), str) and r.get("unit") else None
          for r in app.backend.read_filter("point and his", None)}
    # asked of the one decision (kpi_rollup.decide, #412): the tile program can't call it, so it gets the answer
    return sorted((u for u in us if kpi_rollup.decide("sum", u)[1]), key=lambda u: (u is None, u or ""))


KPI_TILE_FAILED = "This tile could not be computed."
EQUIPS_NOT_USED = ("The equip filter isn't applied to a KPI tile: it shows each site's KPI figure, as the KPI page "
                   "does.")


def _kpi_marks(app, t: dict, r: dict, rng: str, sites: list | None) -> dict:
    """A KPI tile's data, made from the KPI's OWN figures (kpis.kpi, the function the KPI page and GET /kpis read;
    #412): each site's value, data status and goal result, and the portfolio's figure as the total. The tile's own
    fold (over days) and roll-up (across sites) are honoured where kpi_rollup.tile_setting says the result is a
    truthful statistic: each site's value is then its daily figures on the KPI page (same members, bound and
    exclusions) folded the tile's way, and the total those values rolled up the tile's way; a site with no figure on
    the page has none here. Where a setting can't be used, the tile shows the KPI's own figures and one line says
    why. `r`, what the tile program read, gives only what the KPI views don't hold: the marks of the points it
    read, and the sites in scope with no such KPI."""
    from baler.single import kpi_rollup, kpis

    try:
        k = kpis.kpi(app, t["name"], rng, sites, daily=True)
    except kpis.KpiError as exc:
        # no KPI figure can be made (its calcs disagree, no one unit): the tile shows none either, and why
        out = _tile_bounds({**r, "marks_error": str(exc)})
        return {**out, "total": None, "counted": 0, "rollup_note": None, "rollup_words": "no figure",
                "rows": [{**row, "value": None} for row in out.get("rows") or []]}
    p = k["portfolio"]
    was = {str(row.get("site")): row for row in r.get("rows") or []}
    rows = []
    for x in k["sites"]:
        o = was.get(x["site"]) or {}
        row = {"site": x["site"], "dis": x["dis"], "value": x["value"], "points": o.get("points", x["members"]),
               "status": x["status"], "goal": x["goal"], "excluded_days": x["excluded_days"],
               "days_counted": x["days_counted"], "explain": x.get("explain")}
        row |= {f: x[f] for f in ("data_status", "data_says", "goal_result", "goal_says", "switched_off_stale",
                                  "not_trusted", "not_shown") if x.get(f) is not None}
        if o.get("not_trusted") and "not_trusted" not in row:
            # its calc fails the never-sum check (output marks): the KPI views refuse it and show no figure, and so
            # does the tile, with the mark
            row["not_trusted"] = o["not_trusted"]
        rows.append(row)
    rows.sort(key=lambda x: str(x["dis"]))
    have = {x["site"] for x in k["sites"]}
    # sites the KPI leaves out that have no row (gone with a deleted calc), named with why; sites in scope with no
    # such KPI are the tile program's (no_figure)
    stale = {row["site"] for row in rows if row.get("switched_off_stale")}  # shown, never totalled: named with why
    gone = [e for e in p["left_out"] if e["site"] not in have or e["site"] in stale]
    # the tile program's sites with no figure, less those the KPI names itself (a row, or left out with why): one
    # entry each, never every entry of that name, so a same-named site with no such KPI is still said (#414)
    plain = list(r.get("no_figure") or [])
    named = {}  # site id -> its name: each site at most once, however many entries the KPI has for it
    for sid, dis in [(e["site"], e["dis"]) for e in gone] + [(x["site"], x["dis"]) for x in rows]:
        named.setdefault(sid, str(dis))
    for sid, dis in named.items():
        if sid not in was and dis in plain:
            plain.remove(dis)
    # what the KPI leaves out, once per (site, reason): a site with two shared points is said once for that reason
    said = list(dict.fromkeys((e["site"], f"{e['dis']} ({e['reason']})") for e in gone))
    kd = {"kpi": {"rollup": k["rollup"], "better": k["better"], "weight": k.get("weight")}}
    own = None if k.get("rollup_routine") else k["rollup_note"]
    why_not = ("this KPI's figures are divided by floor area, degree days or a parameter, which a tile can't take "
               "day by day" if k["normalise"] else
               "its sites are in more than one currency, which are never combined" if p.get("by_currency") else None)
    st = kpi_rollup.tile_setting(t, kd, k["unit"], why_not, said="can't be added up" in (own or ""))
    note = " ".join(x for x in (own, st["note"]) if x) or None
    total, n = p["value"], p["sites"]
    days = max((x["days_in_range"] for x in k["sites"]), default=None)
    # how many days each site counts, where fewer than the range holds: said once, next to the line
    days_said = kpi_rollup.counted_text(sorted(k["sites"], key=lambda x: str(x["dis"])))
    if st["use"]:  # the tile's own fold and roll-up, over the page's daily figures
        page = {x["site"]: x for x in k["sites"]}
        if st["fold"] == "last":
            # the latest day is ONE day for the whole tile: each site's figure for it, or none and why (#412, round 6)
            st = {**st, "day": kpi_rollup.day_of([x for x in k["sites"] if kpis.counted(x)])}
            missed = []
            for row in rows:
                if row["value"] is None:
                    continue
                x = page[row["site"]]
                # a site the page doesn't count (switched off, stale) has no figure for the day, whatever it stored
                v = dict(x.get("daily") or []).get(st["day"]) if kpis.counted(x) and st["day"] else None
                if v is None:
                    on = f"for {kpi_rollup.day_text(st['day'])}" if st["day"] else "for any day in this range"
                    why = f"no figure {on}: {kpi_rollup.why_no_day(x, st['day'])}"
                    row.update(value=None, not_shown=why)
                    missed.append(f"{row['dis']} has {why}.")
                else:
                    row["value"] = kpis._r(v)
            days_said = " ".join(missed) or None
        elif st["fold"] is not None:
            for row in rows:
                # a row the page doesn't count keeps the page's figure and mark: never folded into a figure shown
                if row["value"] is not None and kpis.counted(page[row["site"]]):
                    row["value"] = kpis._r(kpi_rollup.fold_days([v for _d, v in page[row["site"]].get("daily") or []],
                                                                st["fold"]))
        vals = [row["value"] for row in rows if kpis.counted(row)]
        total, n = kpis._r(kpi_rollup.fold_sites(vals, st["rollup"])), len(vals)
        for row in rows:  # the goal was judged on the KPI's own figure, not this one: no mark on it
            row.update(status=None, goal_result=None, goal_says=None)
    nt = list(dict.fromkeys([row["not_trusted"] for row in rows if row.get("not_trusted")]
                            + ([p["not_trusted"]] if p.get("not_trusted") else []) + list(r.get("not_trusted") or [])))
    out = {**r, "rows": rows, "total": total, "unit": k["value_unit"] or r.get("unit"), "rollup": k["rollup"],
           "counted": n, "no_figure": sorted(plain + [x for _sid, x in said]),
           "rollup_note": note, "rollup_routine": bool(k.get("rollup_routine")),
           "rollup_words": kpi_rollup.tile_words(st, n, len(k["sites"])) if st["use"] else
           _across(k["rollup"], n, k["better"], k.get("weight"), len(k["sites"])),
           # the KPI's own line where it isn't rolled up (it names the members: "see each zone")
           "rollup_text": p["rollup_text"] if k["rollup"] == "none" else
           kpi_rollup.tile_line(st, n, days, len(k["sites"])) if st["use"] else
           kpi_rollup.tile_text(kd, n, days, len(k["sites"])),
           "days_text": None if k["rollup"] == "none" else days_said, "excluded_days": p["excluded_days"],
           "partial_rule": k["partial_rule"], "status": None if st["use"] else p.get("status"),
           "marks": {} if st["use"] else p["marks"], "goal_unit": k["goal_unit"], "rollup_says": p["says"],
           "by_data_status": p["by_data_status"], "by_goal_result": None if st["use"] else p["by_goal_result"]}
    out.pop("not_trusted", None)
    if nt:
        out["not_trusted"] = nt
    # the KPI's own cautions and left-out notes (Baler#414), with what the tile program's reads carried
    cau = list(dict.fromkeys([f"{c['dis']}: {c['caution']}" for c in p.get("cautions") or []]
                             + list(r.get("caution") or [])))
    if cau:
        out["caution"] = cau
    wo = [f"{w['dis']}: computed without {', '.join(w['left_out'])}" for w in p.get("without") or []]
    if wo:
        out["without"] = wo
    if p.get("by_currency"):  # never added into one figure: each currency's total, said
        out["total_says"] = p["note"] + ": " + "; ".join(f"{_fmt(float(v['value']))} {c}" for c, v in p["by_currency"].items()
                                                         if v["value"] is not None)
    elif total is None and p.get("not_shown") and p["not_shown"] not in nt:
        out["total_says"] = p["not_shown"]
    return out


def _across(rollup: str, n: int, better: str = "lower", weight: str | None = None, of: int | None = None) -> str:
    """A KPI tile's short line for the KPI's own roll-up (kpi_rollup.own_words): "averaged across 2 sites"."""
    from baler.single import kpi_rollup

    return kpi_rollup.own_words({"rollup": rollup, "better": better or "lower", "weight": weight}, n, of)


def _tile_bounds(r: dict) -> dict:
    """A percentage tile's rows and total outside 0 to 100 are not figures: blanked, and marked not trusted with
    the reason (#412). With no KPI to ask (its calcs disagree), the tile's unit decides."""
    from baler.single import kpi_rollup

    if r.get("unit") != "%":
        return r
    why, rows = [], []
    for row in r.get("rows") or []:
        if kpi_rollup.outside(row.get("value")):
            w = kpi_rollup.not_trusted(str(row.get("dis")), row["value"])
            why.append(w)
            row = {**row, "value": None, "not_trusted": w}
        rows.append(row)
    out = {**r, "rows": rows}
    if kpi_rollup.outside(r.get("total")):
        why.insert(0, kpi_rollup.not_trusted("the total", r["total"]))
        out["total"] = None
    elif why and r.get("total") is not None:  # a total over a row that can't stand can't either
        why.insert(0, "not trusted: the total holds a site whose figure is not trusted")
        out["total"] = None
    if why:
        out["not_trusted"] = list(dict.fromkeys(why + list(r.get("not_trusted") or [])))
        out["rollup_text"] = f"{why[0]}. {r.get('rollup_text') or ''}".strip()
    return out


def _period(v: dict) -> str:
    """"pastWeek (2026-12-15 to 2026-12-22, America/New_York)": the word and the dates it meant."""
    r = v.get("resolved")
    if not r:
        return v["range"]
    days = r["first"] if r["first"] == r["last"] else f"{r['first']} to {r['last']}"
    zone = r["tz"]
    now = ", to now: the last day in progress" if r.get("partial") else ""
    if not zone:  # sites in several zones, each read over its own local days
        if ";" in r["dates"]:
            return f"{v['range']} (each site's local days: {r['dates']}{now})"
        zone = "each site's local days: " + ", ".join(r.get("zones") or [])
    return f"{v['range']} ({days}, {zone}{now})" if days != v["range"] else f"{days} ({zone}{now})"


def choices(app, sc=None) -> dict:
    """The sites and equips a viewer can pick from (the UI's site and equip pickers): a site-limited caller's
    own (`sc`)."""
    from baler.scope import EVERYTHING

    sc = sc or EVERYTHING
    def ref(v):
        return getattr(v, "id", None)

    def dis(r):
        return str(r.get("dis") or ref(r["id"]))
    sites = [{"id": ref(r["id"]), "dis": dis(r)} for r in app.backend.read_filter("site", 2000, sc)]
    equips = [{"id": ref(r["id"]), "dis": dis(r), "siteRef": ref(r.get("siteRef"))}
              for r in app.backend.read_filter("equip", 5000, sc)]
    return {"sites": sorted(sites, key=lambda x: x["dis"]), "equips": sorted(equips, key=lambda x: x["dis"])}


# ------------------------------------------------------------------ the report (HTML, and plain text for email)

_PALETTE = ("#2a6fdb", "#e0782b", "#2f9e66", "#c0392b", "#7d4cc9", "#8a6d3b", "#d4598f", "#4a7a8c")


def _fmt(v) -> str:
    if v is None:
        return "–"
    if isinstance(v, float):
        if v and abs(v) < 0.005:  # costed, under half a cent: never a bare 0.00 (review round 2)
            return "< 0.01"
        return f"{v:,.2f}" if abs(v) < 1000 else f"{v:,.0f}"
    return str(v)


def _report_tz(v: dict) -> str:
    """The zone a report's times are in: its sites' when they share one, else the install's."""
    from baler import haystack_api as ha

    return (v.get("resolved") or {}).get("tz") or ha._iana(ha.DEFAULT_TZ)


def _at(t, tz: str) -> str:
    """An ISO time, or epoch seconds, on a zone's clock, which it names (#607). A time with no offset (a saved
    function's own) is read on that clock, as the page reads it. A label that is no time (2026-10, Mon, a date) is
    left as it is."""
    from zoneinfo import ZoneInfo

    from baler.single import findings as fx

    if isinstance(t, str):
        try:
            d = datetime.fromisoformat(t) if len(t) > 10 else None  # up to a date, with no time of day: a label
        except ValueError:
            d = None
        if d is None:
            return t[:16]
        t = (d if d.tzinfo else d.replace(tzinfo=ZoneInfo(tz))).timestamp()
    return fx.local(t, tz)


_DASHES = ("", "7 3", "2 3", "9 3 2 3", "14 4")  # as the page's charts (chart.js): lines differ without colour too


def _stroke(i: int, s: dict) -> str:
    """Line i's colour and dash, on the report's chart and in its legend: no two alike (#499). Not trusted: thin, and
    always dashed."""
    dash = _DASHES[i % 5] or ("5 4" if s.get("not_trusted") else "")
    return (f'stroke="{_PALETTE[i % 8]}" stroke-width="{1 if s.get("not_trusted") else 1.5}"'
            + (f' stroke-dasharray="{dash}"' if dash else ""))


def _svg(data: dict, tz: str, w: int = 640, h: int = 200) -> str:
    vals = [v for s in data.get("series", []) for v in s["values"] if v is not None]
    n = len(data.get("ts", []))
    if not vals or n < 2:
        return "<p class=empty>No data in this period.</p>"
    limits = data.get("limits") or []  # [(value, label)]: a dashed line each, always in view (evidence.py)
    lo, hi = min([*vals, *(v for v, _l in limits)]), max([*vals, *(v for v, _l in limits)])
    span = (hi - lo) or 1.0
    pad = 36
    parts = [f'<svg viewBox="0 0 {w} {h + 20}" width="100%" role="img" xmlns="http://www.w3.org/2000/svg">',
             f'<text x="0" y="12" font-size="10" fill="#555">{_fmt(hi)}</text>',
             f'<text x="0" y="{h}" font-size="10" fill="#555">{_fmt(lo)}</text>']
    for i, s in enumerate(data["series"]):  # #628: every line, as the page draws them (not the first 8)
        pts, path = [], []
        for j, v in enumerate(s["values"]):
            if v is None:
                if pts:
                    path.append(pts)
                pts = []
                continue
            x = pad + (w - pad) * j / (n - 1)
            y = 4 + (h - 8) * (1 - (v - lo) / span)
            pts.append(f"{x:.1f},{y:.1f}")
        if pts:
            path.append(pts)
        for seg in path:
            parts.append(f'<polyline fill="none" {_stroke(i, s)} '
                         f'points="{" ".join(seg)}"/>')
    for v, label in limits:
        y = 4 + (h - 8) * (1 - (v - lo) / span)
        parts.append(f'<line x1="{pad}" x2="{w}" y1="{y:.1f}" y2="{y:.1f}" stroke="#b00" stroke-dasharray="6 4"/>'
                     f'<text x="{w}" y="{y + 11 if y < 20 else y - 3:.1f}" font-size="10" fill="#b00" text-anchor="end">{html.escape(label)}</text>')
    first, last = _at(data["ts"][0], tz), _at(data["ts"][-1], tz)
    parts.append(f'<text x="{pad}" y="{h + 16}" font-size="10" fill="#555">{html.escape(first)}</text>')
    parts.append(f'<text x="{w}" y="{h + 16}" font-size="10" fill="#555" text-anchor="end">{html.escape(last)}</text>')
    parts.append("</svg>")
    legend = " ".join(f'<svg width="30" height="10"><line x1="0" x2="30" y1="5" y2="5" {_stroke(i, s)}/></svg> {html.escape(s["name"])}'
                      + (" <b class=warn>(not trusted)</b>" if s.get("not_trusted") else "")
                      + (f' <b class=warn>({html.escape(s["retired"])})</b>' if s.get("retired") else "")
                      + (f' <b class=warn>({html.escape(s["switched_off"])})</b>' if s.get("switched_off") else "")
                      for i, s in enumerate(data["series"]))
    return "".join(parts) + f'<p class=legend>{legend}</p>'


def _tile_marks(d: dict) -> list[tuple[str, str]]:
    """A tile's own marks the kind's lines don't already say (_carry_marks): not trusted for a table or a function
    tile's value; retired and switched off for any kind."""
    out = [("NOT TRUSTED", w) for w in _not_trusted(d)] if d.get("kind") not in ("kpi", "chart") else []
    if (d.get("units_not_judged") or {}).get("words"):  # the alarms and faults tiles: units in scope not judged (#403)
        out.append(("NOT JUDGED", d["units_not_judged"]["words"]))
    for key, label in (("retired", "RETIRED"), ("switched_off", "SWITCHED OFF"),
                       ("shared_by", "LEFT OUT"), ("caution", "CAUTION"), ("without", "WITHOUT")):
        v = d.get(key)
        out += [(label, w) for w in (v if isinstance(v, list) else [v] if v else [])]
    return out


def _not_trusted(d: dict) -> list[str]:
    """A tile's marks: why figures in it (a KPI row, a chart series) aren't trusted (calcs.untrusted)."""
    return list(d.get("not_trusted") or [])


def _value_cell(r: dict):
    if r.get("switched_off_stale"):  # shown, not counted in the total (kpis.counted)
        return f'{_fmt(r["value"])} ⚠ switched off (stale)'
    return f'{_fmt(r["value"])} ⚠ not trusted' if r.get("not_trusted") else r["value"]


def _html_table(columns: list, rows: list) -> str:
    head = "".join(f"<th>{html.escape(str(c))}</th>" for c in columns)
    body = "".join("<tr>" + "".join(f"<td>{html.escape(_fmt(v))}</td>" for v in r) + "</tr>" for r in rows)
    return f"<table><thead><tr>{head}</tr></thead><tbody>{body}</tbody></table>"


DATA_SHAPE = {"failed": "✕", "uncertain": "◐", "good": "●", "waiting": "○"}  # as the page shows them


def _data_word(r: dict) -> str:
    """"✕ failed": a site's data status, its shape and its word (read without colour)."""
    s = r.get("data_status")
    return f"{DATA_SHAPE.get(s, '')} {s}".strip() if s else ""


def _alarm_count(d: dict) -> str:
    """The alarms tile's scope, stated: how many were open when the report was made, and if the list is cut."""
    n = d.get("open", len(d["rows"]))
    acc, aside = d.get("accepted") or 0, d.get("set_aside") or 0
    cut = f" (the first {len(d['rows'])} listed)" if n + acc + aside > len(d["rows"]) else ""
    also = "".join(f"; {k} more {w}, not counted as open" for k, w in (
        (acc, "closed as won't fix (accepted)"), (aside, "set aside as false findings")) if k)
    return (f"{n} open alarm{'' if n == 1 else 's'} in scope when this was generated{cut}{also}" if n
            else f"No open alarms in scope when this was generated{also}.")


def _energy_warnings(d: dict) -> list[str]:
    """The data-quality warnings the Energy tile shows on screen, as sentences, so the report drops none."""
    out = []
    tot = d.get("totals") or {}
    if tot.get("doubtful"):
        out.append("Doubtful: " + str(tot.get("doubtful_reason") or "some of this data is doubtful"))
    for r in d.get("sites") or []:
        if r.get("doubtful") and r.get("doubtful_reason") and r["doubtful_reason"] not in (tot.get("doubtful_reason") or ""):
            out.append(f"{r['dis']}: doubtful: {r['doubtful_reason']}")
    return out


# The sentences the page prints for a tile's data-quality marks (app.js renderTile), so the report carries them in
# the same words: export = screen (review of 65a6f5f, M3).


def _site_says(d: dict) -> list[str]:
    """A KPI tile's site that isn't good, as the page lists it: "<site>: <status>: <why>"."""
    return [f"{r['dis']}: {r['data_status']}: {r.get('data_says') or ''}".rstrip(": ")
            for r in d.get("rows") or [] if r.get("data_status") and r["data_status"] != "good"
            and r.get("data_says") not in (d.get("not_trusted") or [])]  # that reason is the tile's NOT TRUSTED line: once


def _marks_error(d: dict) -> str | None:
    return f"Goal marks: {d['marks_error']}" if d.get("marks_error") else None


def _energy_only(d: dict) -> str | None:
    """What the energy tile's cost adds up, where the page shows it (#477): energy.cost_includes's words, from the
    breakdown the figure was summed from, never a label of its own."""
    tot = d.get("totals") or {}
    has = tot.get("cost") is not None or tot.get("cost_by_currency")
    return f"(cost includes {tot['cost_includes']})" if has and tot.get("cost_includes") else None


def _no_figure(d: dict) -> str | None:
    gone = d.get("no_figure") or []
    # with no row at all, only what the KPI itself left out is here (_kpi_marks): said, never a bare "–"
    return f"no figure: {', '.join(gone)}" if gone else None


def _routine(v: dict) -> str | None:
    """The routine roll-up note, once for the whole report with a count (never once a tile): the KPI tiles whose calc
    was saved before roll-ups were declared, and is rolled up as it was saved."""
    names = [str(t.get("title") or t.get("name")) for t in v.get("tiles") or [] if (t.get("data") or {}).get("rollup_routine")]
    if not names:
        return None
    return (f"No roll-up was chosen for {len(names)} KPI{'' if len(names) == 1 else 's'}: {', '.join(names)}. Each is "
            "rolled up the way its calc was saved; if one is wrong, save its calc with the roll-up you mean.")


def provisional(v: dict) -> list[str]:
    """Why the report's figures may still change, or are not to be relied on as they stand (orchestrator, file 17
    #15: the scheduled report carries the doubtful-data warning, stamped provisional): the range runs to now, the
    energy data is doubtful, or a KPI's data is uncertain or failed. Empty: final."""
    why = []
    if (v.get("resolved") or {}).get("partial"):
        why.append("the period runs to now: its last day is still in progress")
    for t in v.get("tiles") or []:
        d, name = t.get("data") or {}, t.get("title") or t.get("name") or t["type"]
        if d.get("kind") == "energy" and _energy_warnings(d):
            why.append(f"{name}: energy data doubtful")
        if (d.get("units_not_judged") or {}).get("words"):
            why.append(f"{name}: {d['units_not_judged']['words']}")
        if d.get("kind") == "kpi":
            bad = sorted({r.get("data_status") for r in d.get("rows") or []} & {"uncertain", "failed"})
            if bad:
                why.append(f"{name}: data {' and '.join(bad)} at some sites")
    return why


def _scope_words(v: dict) -> str:
    """The report's sites and equipment, by name: "1 site (Riverside Hospital), 1 unit (Operating room 4)"."""
    def some(key, one, many):
        ids = (v.get("scope") or {}).get(key) or []
        if not ids:
            return None
        dis = {c["id"]: c["dis"] for c in (v.get("choices") or {}).get(key) or []}
        names = [str(dis.get(i, i)) for i in ids]
        more = f" and {len(names) - 5} more" if len(names) > 5 else ""
        return f"{len(ids)} {one if len(ids) == 1 else many} ({', '.join(names[:5])}{more})"
    return ", ".join(x for x in (some("sites", "site", "sites") or "all sites", some("equips", "unit", "units")) if x)


REPORT_CSS = (
    "body{font:14px system-ui,sans-serif;color:#222;max-width:900px;margin:24px auto;padding:0 16px}"
    "h1{font-size:22px;margin:0}.meta{color:#666;margin:4px 0 20px}"
    ".tile{break-inside:avoid;border:1px solid #ddd;border-radius:6px;padding:12px 16px;margin:0 0 16px}"
    "h2{font-size:15px;margin:0 0 8px}.big{font-size:28px;margin:4px 0}.big small{font-size:14px;color:#666}"
    "table{border-collapse:collapse;width:100%;font-size:13px}th,td{text-align:left;padding:3px 8px;"
    "border-bottom:1px solid #eee}th{color:#555}.note,.legend,.empty{color:#666;font-size:12px}"
    ".error{color:#b00}.warn{color:#9a5b00;font-size:13px}@media print{body{margin:0}}")


def send_page(h, text: str) -> None:
    """A page to print: nothing in it can load or run anything."""
    page = text.encode()
    h.send_response(200)
    h.send_header("Content-Type", "text/html; charset=utf-8")
    h.send_header("Content-Length", str(len(page)))
    h.send_header("Content-Security-Policy", "default-src 'none'; style-src 'unsafe-inline'; img-src data:")
    h.end_headers()
    h.wfile.write(page)


def render_html(v: dict) -> str:
    out, tz = [], _report_tz(v)
    why = provisional(v)
    if why:
        out.append(f'<p class=warn><b>PROVISIONAL</b>: {html.escape("; ".join(why))}</p>')
    for t in v["tiles"]:
        d = t["data"]
        title = html.escape(t.get("title") or t.get("name") or t.get("filter") or t.get("fn") or t["type"])
        out.append(f'<section class="tile"><h2>{title}</h2>')
        kind = d.get("kind")
        if kind == "error":
            out.append(f'<p class=error>{html.escape(d["error"])}</p>')
        elif kind == "kpi":
            unit = html.escape(str(d.get("unit") or ""))
            out.append(f'<p class=big>{html.escape(_fmt(d.get("total")))} <small>{unit}</small></p>')
            if d.get("rows"):
                n = d.get("counted", sum(1 for r in d["rows"] if r.get("value") is not None))
                gone = d.get("no_figure") or []
                out.append(f'<p class=note>{html.escape(d.get("rollup_words") or _across(d.get("rollup") or "sum", n))}'
                           + (f' · no figure: {html.escape(", ".join(gone))}' if gone else "") + '</p>')
                if d.get("rollup_note"):
                    out.append(f'<p class=note>{html.escape(d["rollup_note"])}</p>')
                if d.get("rollup_says"):
                    out.append(f'<p class=note>{html.escape(d["rollup_says"])}</p>')
                if d.get("rollup_text"):
                    out.append(f'<p class=note>{html.escape(d["rollup_text"])}</p>')
                if d.get("days_text"):
                    out.append(f'<p class=note>{html.escape(d["days_text"])}</p>')
                if d.get("total_says"):
                    out.append(f'<p class=note>{html.escape(d["total_says"])}</p>')
                out.append(_html_table(["Site", "Value", "Data", "Goal"],
                                       [[r["dis"], _value_cell(r), _data_word(r), r.get("goal_result") or ""]
                                        for r in d["rows"]]))
                says = _site_says(d)
                if says:
                    out.append("<ul class=note>" + "".join(f"<li>{html.escape(x)}</li>" for x in says) + "</ul>")
            else:  # no site has a figure: what was left out, and why, is still said
                out += [f'<p class=note>{html.escape(x)}</p>' for x in (_no_figure(d), d.get("rollup_says")) if x]
            if d.get("excluded_days"):
                out.append(f'<p class=note>{d["excluded_days"]} partial day{"s" if d["excluded_days"] != 1 else ""} '
                           f'left out ({html.escape(", ".join(d.get("partial_rule") or []))})</p>')
            if _marks_error(d):
                out.append(f'<p class=note>{html.escape(_marks_error(d))}</p>')
        elif kind == "chart":
            out.append(_svg(d, d.get("tz") or tz))
        if kind in ("kpi", "chart"):
            for w in _not_trusted(d):
                out.append(f'<p class=warn><b>NOT TRUSTED</b>: {html.escape(w)} (left out of the total)</p>'
                           if kind == "kpi" else f'<p class=warn><b>NOT TRUSTED</b> (dashed): {html.escape(w)}</p>')
        elif kind == "table":
            out.append(_html_table(d["columns"], d["rows"]))
        elif kind == "alarms":
            out.append(f'<p class=note>{_alarm_count(d)}</p>')
            out.append(_html_table(["Site", "Point", "Rule", "Severity", "Opened", "Acked"],
                                   [[a.get("site"), a["point"], a["rule"],
                                     a.get("decided") if a.get("accepted") or a.get("set_aside") else a["severity"],
                                     _at(a["opened_at"], tz),
                                     "yes" if a["acked"] else "no"] for a in d["rows"]]) if d["rows"]
                       else "<p class=empty>No open alarms.</p>")
        elif kind == "energy":
            tot = d["totals"]
            out.append(f'<p class=big>{html.escape(_fmt(tot["kwh"]))} <small>kWh'
                       + (f' · cost {html.escape(_money(tot))}'
                          if tot["cost"] is not None or tot.get("cost_by_currency") else "")
                       + (f" {html.escape(_energy_only(d))}" if _energy_only(d) else "") + "</small></p>")
            # the record is at least as honest as the screen: every data-quality warning the page shows is here
            for w in _energy_warnings(d):
                out.append(f'<p class=warn>{html.escape(w)}</p>')
            per = sorted({r.get("kwh_per_area_unit") for r in d["sites"] if r.get("kwh_per_area_unit")})
            one = len(per) <= 1  # one unit: in the head; several (ft² and m²): in each cell
            out.append(_html_table(["Site", "kWh", "Peak kW", _cost_head(tot), per[0] if len(per) == 1 else "kWh per area",
                                    "HDD", "CDD"],
                                   [[r["dis"], f'{_fmt(r["kwh"])} ⚠ doubtful' if r.get("doubtful") else r["kwh"],
                                     r["peak_kw"], _cost_cell(r, tot),
                                     r["kwh_per_area"] if one or r["kwh_per_area"] is None
                                     else f"{_fmt(r['kwh_per_area'])} {r.get('kwh_per_area_unit') or ''}".strip(),
                                     _dd(r, "hdd"), _dd(r, "cdd")]
                                    for r in d["sites"]]))
        elif kind == "faults":
            tot = d["totals"]
            out.append(f'<p class=big>{_fmt(tot["hours"])} <small>fault hours'
                       + (f' · cost {html.escape(_money(tot))}' + html.escape(_uncosted(tot))
                          if tot["cost"] is not None or tot.get("cost_by_currency") or tot.get("cost_ranges") else "")
                       + "</small></p>")
            out.append(_html_table(["Rule", "Equip", "Site", "Hours", _cost_head(tot)],
                                   [[r["rule"], r["equip_dis"] + (f" ({r['decided']})" if r.get("decided") else ""),
                                     r["site_dis"], _fault_hours(r),
                                     _fault_cost(r) if r.get("cost") is None else _cost_cell(r, tot)]
                                    for r in d["rows"]]) if d["rows"] else "<p class=empty>No faults in this period.</p>")
            if d.get("accepted"):  # #469: whether the faults closed as won't fix are in these figures
                out.append(f'<p class="note accepted">{html.escape(d["accepted"]["words"])}</p>')
            out += [f"<p class=note>{html.escape(x)}</p>" for x in _not_judged_lines(d)]
            out += [f"<p class=note>{html.escape(x)}</p>" for x in _data_quality_lines(d)]
        out += [f'<p class=warn><b>{html.escape(label)}</b>: {html.escape(w)}</p>' for label, w in _tile_marks(d)]
        if d.get("scope_says"):
            out.append(f'<p class=note>{html.escape(d["scope_says"])}</p>')
        out.append("</section>")
    if _routine(v):
        out.append(f"<p class=note>{html.escape(_routine(v))}</p>")
    return ("<!DOCTYPE html><html><head><meta charset=utf-8>"
            f"<title>{html.escape(v['name'])}</title><style>{REPORT_CSS}</style></head><body><h1>{html.escape(v['name'])}</h1>"
            f"<p class=meta>{html.escape(_scope_words(v))} · {html.escape(_period(v))} · generated "
            f"{html.escape(_at(v['generated_at'], tz))}</p>"
            + "".join(out) + "</body></html>")


def render_text(v: dict) -> str:
    lines = [v["name"], f"{_scope_words(v)}, {_period(v)}, generated {_at(v['generated_at'], _report_tz(v))}", ""]
    why = provisional(v)
    if why:
        lines[1:1] = [f"PROVISIONAL: {'; '.join(why)}"]
    for t in v["tiles"]:
        d = t["data"]
        lines.append(f"== {t.get('title') or t.get('name') or t.get('filter') or t['type']}")
        kind = d.get("kind")
        if kind == "kpi":
            lines.append(f"{_fmt(d.get('total'))} {d.get('unit') or ''}".rstrip())
            if _no_figure(d):
                lines.append(f"  {_no_figure(d)}")
            if d.get("rollup_note"):
                lines.append(f"  {d['rollup_note']}")
            if d.get("rollup_says"):
                lines.append(f"  {d['rollup_says']}")
            if d.get("rollup_text"):
                lines.append(f"  {d['rollup_text']}")
            if d.get("days_text"):
                lines.append(f"  {d['days_text']}")
            if d.get("total_says"):
                lines.append(f"  {d['total_says']}")
            lines += [f"  {r['dis']}: {_fmt(r['value'])}" + (" NOT TRUSTED" if r.get("not_trusted") else "")
                      + (" SWITCHED OFF (STALE), not in the total" if r.get("switched_off_stale") else "")
                      + (f" [{_data_word(r)}]" if r.get("data_status") else "")
                      + (f" ({r['goal_result']})" if r.get("goal_result") else "") for r in d.get("rows", [])]
            lines += [f"  {x}" for x in _site_says(d)]
            if d.get("excluded_days"):
                lines.append(f"  {d['excluded_days']} partial days left out")
            if _marks_error(d):
                lines.append(f"  {_marks_error(d)}")
        elif kind == "table":
            lines += ["  " + " | ".join(_fmt(x) for x in r) for r in d["rows"][:50]]
        elif kind == "chart":
            lines.append(f"  (chart: {len(d.get('series', []))} series, {len(d.get('ts', []))} points; see HTML)")
            lines += [f"  NOT TRUSTED: {s_['name']}" for s_ in d.get("series", []) if s_.get("not_trusted")]
            lines += [f"  RETIRED: {s_['name']}: {s_['retired']}" for s_ in d.get("series", []) if s_.get("retired")]
            lines += [f"  SWITCHED OFF: {s_['name']}: {s_['switched_off']}" for s_ in d.get("series", [])
                      if s_.get("switched_off")]
        if kind in ("kpi", "chart"):
            lines += [f"  NOT TRUSTED: {w}" for w in _not_trusted(d)]
        elif kind == "alarms":
            lines.append(f"  {_alarm_count(d)}")
            lines += [f"  {a.get('decided') if a.get('accepted') or a.get('set_aside') else a['severity']}: "
                      f"{a['site'] + ': ' if a.get('site') else ''}{a['point']} - {a['message']}"
                      for a in d["rows"]]
        elif kind == "energy":
            lines.append(f"  {_fmt(d['totals']['kwh'])} kWh, cost {_money(d['totals'])}"
                         + (f" {_energy_only(d)}" if _energy_only(d) else ""))
            lines += [f"  WARNING {w}" for w in _energy_warnings(d)]
            lines += [f"  {r['dis']}: {_fmt(r['kwh'])} kWh, cost {_fmt(r['cost'])} {r.get('currency') or ''}".rstrip()
                      + f", HDD {_dd(r, 'hdd')}, CDD {_dd(r, 'cdd')}" for r in d["sites"]]
        elif kind == "faults":
            lines.append(f"  {_fmt(d['totals']['hours'])} fault hours, cost {_money(d['totals'])}{_uncosted(d['totals'])}")
            lines += [f"  {r['rule']} on {r['equip_dis']}{' (' + r['site_dis'] + ')' if r.get('site_dis') else ''}: "
                      f"{_fault_hours(r, ' h')}, cost "
                      f"{_fmt(_fault_cost(r) if r.get('cost') is None else _cost_cell(r, d['totals']))}"
                      for r in d["rows"][:20]]
            lines += [f"  {d['accepted']['words']}"] if d.get("accepted") else []
            lines += ["  " + x for x in _not_judged_lines(d)]
            lines += ["  " + x for x in _data_quality_lines(d)]
        elif kind == "error":
            lines.append(f"  error: {d['error']}")
        lines += [f"  {label}: {w}" for label, w in _tile_marks(d)]
        if d.get("scope_says"):
            lines.append(f"  {d['scope_says']}")
        lines.append("")
    if _routine(v):
        lines.append(_routine(v))
    return "\n".join(lines)


def send_report(app, d: dict) -> dict:
    from baler import mailer
    from baler.single import energy, history

    with history.own(f"report {d['id']}"):  # a scheduled report: what its tiles' code writes is the report's
        v = view(app, d)
    if energy.hide_rates(None):  # recipients are arbitrary: the setting, not a role
        v = {**v, "tiles": [{**t, "data": energy.redact(t.get("data"))} for t in v["tiles"]]}
    to = [a.strip() for a in (d.get("report_to") or "").split(",") if a.strip()]
    err = None
    try:
        mailer.send(to, f"{'PROVISIONAL: ' if provisional(v) else ''}{d['name']} ({_period(v)})", render_text(v),
                    html=render_html(v))
    except Exception as exc:  # noqa: BLE001 - recorded on the dashboard
        err = f"{type(exc).__name__}: {exc}"
    with app.pool.connection() as conn, conn.transaction():
        conn.execute("UPDATE dashboards SET last_report = ?, last_report_error = ? WHERE id = ?",
                     (time.time(), err, d["id"]))
    if err:
        print(f"report {d['name']!r} failed: {err}", flush=True)
    return {"ok": err is None, "error": err, "to": to}


def tick(app, now: float | None = None) -> list[str]:
    """Send every report that is due (each on its own thread)."""
    from baler.single import jobs

    now = now or time.time()
    sent = []
    for d in dashboards(app):
        if not d["report_schedule"] or (d["next_report"] or 0) > now:
            continue
        with app.pool.connection() as conn, conn.transaction():
            conn.execute("UPDATE dashboards SET next_report = ? WHERE id = ?",
                         (jobs.next_due(d["report_schedule"], now), d["id"]))
        # in the caller's context: a request's writer goes with its report; the scheduler's has none (send_report's
        # own). Its graph writes are the engine's (write_guard), keeping a site-limited caller's sites
        ctx = contextvars.copy_context()
        threading.Thread(target=ctx.run, args=(write_guard.machine_target("engine", send_report), app, d), name="report",
                         daemon=True).start()
        sent.append(d["id"])
    return sent


# ------------------------------------------------------------------ routes

def _list_arg(query: dict, key: str) -> list | None:
    if key not in query:
        return None
    raw = query[key][0] if isinstance(query[key], list) else query[key]
    return [x for x in str(raw).split(",") if x.strip()]


def mine(sc, d: dict, editing: bool = False) -> bool:
    """Whether a site-limited caller sees dashboard `d`: one scoped to their sites, or (to read, not to change)
    a portfolio one, whose data they then read for their sites only."""
    from baler.single import access

    if not access.limited(sc):
        return True
    s, e = d["scope"].get("sites") or [], d["scope"].get("equips") or []
    if not s and not e:
        return not editing
    return all(sc.allows_site(x) for x in s) and all(sc.allows(access.to_uri(x)) for x in e)


VIEWER_HIDDEN = {"created_by"}  # who made it (an email): not to a viewer, as /jobs and /calendar


def _shown(claims: dict, d: dict) -> dict:
    return {k: v for k, v in d.items() if k not in VIEWER_HIDDEN} if claims.get("role") == "viewer" else d


def register(app) -> None:
    from baler.single import access, energy
    from baler.single.app import json_body, require, send_json

    def editor(h):
        claims = require(h, app)
        if claims and claims.get("role") not in EDITORS:
            send_json(h, 403, {"error": "admins and operators only"})
            return None
        return claims

    @app.route("GET", "/dashboards")
    def list_(h, app, path, query, body):
        claims = require(h, app)
        if claims:
            sc = access.scope(app, claims)
            send_json(h, 200, [_shown(claims, d) for d in dashboards(app) if mine(sc, d)])

    @app.route("GET", "/dashboards/", "/dashboards/_/(choices|kpis)", "/dashboards/{id}", "/dashboards/{id}/(data|report)")
    def one(h, app, path, query, body):
        claims = require(h, app)
        if not claims:
            return
        sc = access.scope(app, claims)
        parts = path.strip("/").split("/")
        if len(parts) == 3 and parts[1] == "_":  # what the builder and pickers offer
            if parts[2] == "choices":
                send_json(h, 200, choices(app, sc))
            elif parts[2] == "kpis":
                from baler.single import kpis

                send_json(h, 200, kpis.names(app, sc))
            else:
                send_json(h, 404, {"error": "not found"})
            return
        d = get(app, parts[1]) if len(parts) >= 2 else None
        if d is not None and not mine(sc, d):
            d = None
        if d is None:
            send_json(h, 404, {"error": "no such dashboard"})
            return
        if len(parts) == 2:
            send_json(h, 200, _shown(claims, d))
            return
        rng = (query.get("range") or [None])[0]
        try:
            # the printable report may be passed on to anyone: it hides the rates whenever the setting is on
            hide = energy.hide_rates(None if parts[2] == "report" else claims)
            # #469: ?accepted=include puts the faults closed as won't fix in the hours and cost (default: left out)
            v = view(app, d, _list_arg(query, "sites"), _list_arg(query, "equips"), rng, sc, hide,
                     (query.get("accepted") or [""])[0] == "include") \
                if parts[2] in ("data", "report") else None
        except access.NotFound as exc:
            send_json(h, 404, {"error": str(exc)})
            return
        if parts[2] == "data":
            send_json(h, 200, v)
        elif parts[2] == "report":
            send_page(h, render_html(v))
        else:
            send_json(h, 404, {"error": "not found"})

    @app.route("POST", "/dashboards")
    def save_(h, app, path, query, body):
        claims = editor(h)
        if not claims:
            return
        req = json_body(h)
        sc = access.scope(app, claims)
        if access.limited(sc):
            # a site-limited operator saves dashboards of their sites, never over another's, and without function
            # tiles (admin code that needn't keep to a site list, run for whoever reads or receives the report)
            old = get(app, str(req.get("id"))) if req.get("id") else None
            if old is not None and not mine(sc, old, editing=True):
                send_json(h, 404, {"error": "no such dashboard"})
                return
            draft = {"scope": _clean_scope(req.get("scope"))}
            if not draft["scope"]["sites"] or not mine(sc, draft, editing=True):
                send_json(h, 404 if draft["scope"]["sites"] else 400,
                          {"error": "no such site" if draft["scope"]["sites"] else "choose your sites in scope.sites"})
                return
            if any(isinstance(t, dict) and t.get("type") == "function" for t in req.get("tiles") or []):
                send_json(h, 403, {"error": f"function tiles: {access.REFUSED_MESSAGE}"})
                return
        try:
            from baler.single.edit import (
                _who as who_is,  # a key by its name, never its id
            )
            send_json(h, 200, save(app, req, who_is(app, claims) or claims.get("sub")))
        except ValueError as exc:
            send_json(h, 400, {"error": str(exc)})

    @app.route("POST", "/dashboards/", "/dashboards/{id}/send")
    def send_(h, app, path, query, body):
        claims = editor(h)
        if not claims:
            return
        parts = path.strip("/").split("/")
        d = get(app, parts[1]) if len(parts) == 3 and parts[2] == "send" else None
        if d is not None and not mine(access.scope(app, claims), d, editing=True):
            d = None
        if d is None:
            send_json(h, 404, {"error": "no such dashboard"})
            return
        if not d.get("report_to"):
            send_json(h, 400, {"error": "set report_to first"})
            return
        send_json(h, 200, send_report(app, d))

    @app.route("DELETE", "/dashboards/", "/dashboards/{id}")
    def del_(h, app, path, query, body):
        claims = editor(h)
        if claims:
            did = path.strip("/").split("/")[1]
            d = get(app, did)
            ok = d is not None and mine(access.scope(app, claims), d, editing=True) and delete(app, did)
            send_json(h, 200 if ok else 404, {"deleted": ok} if ok else {"deleted": False, "error": "no such dashboard"})
