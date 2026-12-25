"""
Dashboards and scheduled reports for single-node Baler.

A dashboard is a saved list of tiles and a scope. Anyone logged in can
open one (a link is `#dash/<id>`, with `?sites=` and `?range=` to look at
other sites or another period without changing it); admins and operators
assemble and save them from the UI with no code.

    scope:  {"sites": [site ids], "equips": [equip ids]}   (empty = the whole portfolio)
    range:  a span word the console's his_read takes: "today", "yesterday", "pastWeek" (the last 7 days, the default),
            "lastWeek" (the previous calendar week), "pastMonth", "lastMonth", "2026-12", "2026-12-01..2026-12-07"
    tiles:  {"type": "kpi",   "title", "name": <a kpi() name>, "fold": last|sum|mean|min|max,
                              "rollup": sum|mean|min|max}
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

import html
import json
import re
import threading
import time
import uuid
from datetime import datetime, timezone

from baler.single import ranges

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

def _fold(s, how):
    s = s.dropna()
    if not len(s):
        return None
    return _num(s.iloc[-1] if how == "last" else getattr(s.astype(float), how)())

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
    pts = _scope(read_all("kpi and point and dis==" + json.dumps(t["name"])))
    if not len(pts):
        return {"kind": "kpi", "rows": [], "total": None, "unit": None}
    his = _his(pts)
    how = t.get("rollup") or "sum"

    def _roll(vals):
        if not vals:
            return None
        return _num(sum(vals) / len(vals) if how == "mean" else min(vals) if how == "min"
                    else max(vals) if how == "max" else sum(vals))

    # one row per site: a site with several KPI points (one per equip, or several calcs of one name) folds them
    # with the tile's roll-up first, so no site is listed twice and the portfolio counts each site once
    per: dict = {}
    for _, p in pts.iterrows():
        v = _fold(his[p["id"]], t.get("fold") or "last") if p["id"] in his else None
        owner = p.get("siteRef") if isinstance(p.get("siteRef"), str) else p.get("equipRef")
        per.setdefault(owner, []).append(v)
    rows = [{"site": o, "dis": SITE_DIS.get(o, o), "value": _roll([v for v in vs if v is not None]), "points": len(vs)}
            for o, vs in per.items()]
    # sites in scope with no such KPI are named apart (no_figure), not dropped silently; rows stay one per site
    # that has the KPI, as the marks and the KPI views have them
    no_figure = sorted(str(SITE_DIS.get(sid, sid)) for sid in (SITES if SITES is not None else list(SITE_DIS))
                       if sid not in per) if EQUIPS is None else []
    total = _roll([r["value"] for r in rows if r["value"] is not None])
    unit = pts["unit"].dropna().iloc[0] if "unit" in pts and pts["unit"].notna().any() else None
    rows.sort(key=lambda r: str(r["dis"]))
    return {"kind": "kpi", "rows": rows, "total": total, "rollup": how, "unit": unit,
            "counted": sum(1 for r in rows if r["value"] is not None), "no_figure": no_figure}

def _chart_tile(t):
    pts = _scope(read_all(t["filter"]))
    pts = pts[pts["his"] == True] if "his" in pts else pts.iloc[0:0]  # noqa: E712
    pts = pts.head(200)
    his = _his(pts)
    if not len(his.columns):
        return {"kind": "chart", "ts": [], "series": []}
    his = rollup(his.apply(pd.to_numeric, errors="coerce"), t.get("interval") or "1h", t.get("fold") or "mean")
    if (t.get("by") or "site") == "site" and "siteRef" in pts:
        site_of = dict(zip(pts["id"], pts["siteRef"]))
        his = his.T.groupby(lambda c: site_of.get(c)).mean().T
        return _chart(his, SITE_DIS)
    return _chart(his.iloc[:, :20], dict(zip(pts["id"], pts["dis"] if "dis" in pts else pts["id"])))

def _table_tile(t):
    recs = _scope(read_all(t["filter"]))
    cols = [c for c in (t.get("columns") or ["dis"]) if c in recs.columns]
    out = recs[cols].copy() if cols else recs[["id"]]
    for c in ("siteRef", "equipRef"):
        if c in out:
            out[c] = out[c].map(lambda v: SITE_DIS.get(v, v))
    return _table(out)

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
for t in TILES:
    try:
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
        out["fold"] = t.get("fold") if t.get("fold") in FOLDS else "last"
        out["rollup"] = t.get("rollup") if t.get("rollup") in ("sum", "mean", "min", "max") else "sum"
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
    return f" (excludes {_fmt(tot.get('hours_not_costed'))} h of {n} fault{'s' if n != 1 else ''} not costed)" if n else ""


def _money(tot: dict) -> str:
    """A cost total; in several currencies each on its own, never added (QA B11)."""
    by = tot.get("cost_by_currency")
    if by:
        return "; ".join(f"{_fmt(x['cost'] if isinstance(x, dict) else x)} {c}" for c, x in by.items())
    return f"{_fmt(tot.get('cost'))} {tot.get('currency') or ''}".strip()


def _fault_cost(r: dict):
    return "not costed" if r.get("cost") is None else r["cost"]


def _cost_head(tot: dict) -> str:
    cur = tot.get("currency")
    return f"Cost ({cur})" if cur and cur != "mixed" else "Cost"


def _cost_cell(r: dict, tot: dict):
    """In a mixed-currency table each cost carries its own currency."""
    if tot.get("currency") == "mixed" and r.get("cost") is not None:
        return f"{_fmt(r['cost'])} {r.get('currency') or ''}".strip()
    return r.get("cost")


def _faults_tile(app, sites: list | None, equips: list | None, rng: str) -> dict:
    from baler.single import faults

    f = faults.history(app, rng, sites, equips)
    return {"kind": "faults", "totals": f["totals"], "by_site": f["by_site"], "range": rng, "resolved": f["resolved"],
            "rows": [{k: r.get(k) for k in ("rule", "equip_dis", "site_dis", "hours", "cost", "occurrences", "open",
                                            "evidence", "currency", "cost_per_hour", "cost_basis", "not_costed")}
                     for r in f["rows"][:50]]}


def _alarms_tile(app, sites: list | None, equips: list | None, rng: str | None = None) -> dict:
    from baler.single import alarms

    rows = [a for a in alarms.list_alarms(app, "open") if a.get("cleared_at") is None]
    if sites is not None or equips is not None:
        import openhay as oh

        refs = list(dict.fromkeys(a["point_ref"] for a in rows))
        recs = app.backend.read_ids([oh.Ref(r) for r in refs]) if refs else []
        owner = {}
        for rec in recs:
            if rec:
                s, e = rec.get("siteRef"), rec.get("equipRef")
                owner[rec["id"].id] = (getattr(s, "id", None), getattr(e, "id", None))
        rows = [a for a in rows if (sites is None or owner.get(a["point_ref"], (None, None))[0] in sites)
                and (equips is None or owner.get(a["point_ref"], (None, None))[1] in equips)]
    return {"kind": "alarms", "rows": [{"point": a["point_dis"], "rule": a["rule_name"], "message": a["message"],
                                        "severity": a["severity"], "opened_at": a["opened_at"],
                                        "acked": a["acked_at"] is not None} for a in rows[:200]]}


def _energy_tile(app, sites: list | None, equips: list | None, rng: str) -> dict:
    from baler.single import energy

    e = energy.summary(app, rng, sites)
    return {"kind": "energy", "totals": e["totals"], "range": rng, "resolved": e["resolved"],
            "sites": [{k: r.get(k) for k in ("dis", "kwh", "peak_kw", "peak_at", "cost", "currency", "kwh_per_area", "kwh_per_area_unit", "hdd",
                                             "cdd", "doubtful", "doubtful_reason", "cost_note")}
                      for r in e["sites"]]}


SERVER_TILES = {"alarms": _alarms_tile, "faults": _faults_tile, "energy": _energy_tile}


def view(app, d: dict, sites: list | None = None, equips: list | None = None, rng: str | None = None,
         sc=None) -> dict:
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
            got = view(app, {**d, "tiles": [t for t in d["tiles"] if t["type"] != "function"]}, sites, equips, rng, sc)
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
        res = app.console.run("import json\n" + TEMPLATE, None, variables={
            "TILES": tiles, "SITES": s_arg, "EQUIPS": e_arg, "RANGE": rng,
            "RANGE_START": datetime.fromtimestamp(resolved["start"], timezone.utc).isoformat(),
            "RANGE_END": datetime.fromtimestamp(resolved["end"], timezone.utc).isoformat(), "SPANS": spans})
        if not res.get("ok"):
            results = [{"kind": "error", "error": res.get("error") or "failed"} for _ in tiles]
        else:
            results = res.get("value") or []
            if isinstance(results, str):  # not JSON-able: the template broke its own promise
                results = [{"kind": "error", "error": "unexpected result"} for _ in tiles]
    else:
        results = [{} for _ in tiles]
    out = []
    for t, r in zip(tiles, results):
        if t["type"] in SERVER_TILES:
            try:
                r = SERVER_TILES[t["type"]](app, s_arg, e_arg, rng)
            except Exception as exc:  # noqa: BLE001 - one tile's failure stays in that tile
                r = {"kind": "error", "error": f"{type(exc).__name__}: {exc}"}
        if t["type"] == "kpi" and isinstance(r, dict) and r.get("kind") == "kpi":
            r = _kpi_marks(app, t, r, rng, s_arg)
        out.append({**t, "data": r})
    return {"id": d["id"], "name": d["name"], "range": rng, "resolved": resolved, "scope": {"sites": sites, "equips": equips},
            "generated_at": datetime.now(timezone.utc).isoformat(), "tiles": out, "choices": choices(app, sc)}


def _kpi_marks(app, t: dict, r: dict, rng: str, sites: list | None) -> dict:
    """A KPI tile's rows with each site's data status (failed, uncertain, good, waiting) and goal result (within,
    near, outside; none without a trustworthy figure), the roll-up of both in a sentence, and the days the KPI's
    partial rule left out (baler.single.kpis), as the KPI views have them."""
    from baler.single import kpis

    try:
        k = kpis.kpi(app, t["name"], rng, sites)
    except kpis.KpiError as exc:
        return {**r, "marks_error": str(exc)}
    by = {x["site"]: x for x in k["sites"]}
    rows = []
    for row in r.get("rows") or []:
        x = by.get(str(row.get("site")))
        rows.append({**row, **({"status": x["status"], "goal": x["goal"], "excluded_days": x["excluded_days"],
                                "days_counted": x["days_counted"], "explain": x.get("explain")}
                               | {f: x.get(f) for f in ("data_status", "data_says", "goal_result", "goal_says")}
                               if x else {})})
    p = k["portfolio"]
    return {**r, "rows": rows, "excluded_days": p["excluded_days"],
            "partial_rule": k["partial_rule"], "status": p.get("status"),
            "marks": p["marks"], "goal_unit": k["goal_unit"], "rollup_says": p["says"],
            "by_data_status": p["by_data_status"], "by_goal_result": p["by_goal_result"]}


def _period(v: dict) -> str:
    """"pastWeek (2026-12-15 to 2026-12-22, America/New_York)": the word and the dates it meant."""
    r = v.get("resolved")
    if not r:
        return v["range"]
    days = r["first"] if r["first"] == r["last"] else f"{r['first']} to {r['last']}"
    zone = r["tz"]
    if not zone:  # sites in several zones, each read over its own local days
        if ";" in r["dates"]:
            return f"{v['range']} (each site's local days: {r['dates']})"
        zone = "each site's local days: " + ", ".join(r.get("zones") or [])
    return f"{v['range']} ({days}, {zone})" if days != v["range"] else f"{days} ({zone})"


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
        return f"{v:,.2f}" if abs(v) < 1000 else f"{v:,.0f}"
    return str(v)


def _svg(data: dict, w: int = 640, h: int = 200) -> str:
    vals = [v for s in data.get("series", []) for v in s["values"] if v is not None]
    n = len(data.get("ts", []))
    if not vals or n < 2:
        return "<p class=empty>No data in this period.</p>"
    lo, hi = min(vals), max(vals)
    span = (hi - lo) or 1.0
    pad = 36
    parts = [f'<svg viewBox="0 0 {w} {h + 20}" width="100%" role="img" xmlns="http://www.w3.org/2000/svg">',
             f'<text x="0" y="12" font-size="10" fill="#555">{_fmt(hi)}</text>',
             f'<text x="0" y="{h}" font-size="10" fill="#555">{_fmt(lo)}</text>']
    for i, s in enumerate(data["series"][:8]):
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
            parts.append(f'<polyline fill="none" stroke="{_PALETTE[i % 8]}" stroke-width="1.5" '
                         f'points="{" ".join(seg)}"/>')
    first, last = data["ts"][0][:16].replace("T", " "), data["ts"][-1][:16].replace("T", " ")
    parts.append(f'<text x="{pad}" y="{h + 16}" font-size="10" fill="#555">{html.escape(first)}</text>')
    parts.append(f'<text x="{w}" y="{h + 16}" font-size="10" fill="#555" text-anchor="end">{html.escape(last)}</text>')
    parts.append("</svg>")
    legend = " ".join(f'<span style="color:{_PALETTE[i % 8]}">&#9632;</span> {html.escape(s["name"])}'
                      for i, s in enumerate(data["series"][:8]))
    return "".join(parts) + f'<p class=legend>{legend}</p>'


def _html_table(columns: list, rows: list) -> str:
    head = "".join(f"<th>{html.escape(str(c))}</th>" for c in columns)
    body = "".join("<tr>" + "".join(f"<td>{html.escape(_fmt(v))}</td>" for v in r) + "</tr>" for r in rows)
    return f"<table><thead><tr>{head}</tr></thead><tbody>{body}</tbody></table>"


DATA_SHAPE = {"failed": "✕", "uncertain": "◐", "good": "●", "waiting": "○"}  # as the page shows them


def _data_word(r: dict) -> str:
    """"✕ failed": a site's data status, its shape and its word (read without colour)."""
    s = r.get("data_status")
    return f"{DATA_SHAPE.get(s, '')} {s}".strip() if s else ""


def render_html(v: dict) -> str:
    out = []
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
                out.append(f'<p class=note>{html.escape(d.get("rollup") or "")} of {n} site{"" if n == 1 else "s"}'
                           + (f' · no figure: {html.escape(", ".join(gone))}' if gone else "") + '</p>')
                if d.get("rollup_says"):
                    out.append(f'<p class=note>{html.escape(d["rollup_says"])}</p>')
                out.append(_html_table(["Site", "Value", "Data", "Goal"],
                                       [[r["dis"], r["value"], _data_word(r), r.get("goal_result") or ""] for r in d["rows"]]))
            if d.get("excluded_days"):
                out.append(f'<p class=note>{d["excluded_days"]} partial day{"s" if d["excluded_days"] != 1 else ""} '
                           f'left out ({html.escape(", ".join(d.get("partial_rule") or []))})</p>')
        elif kind == "chart":
            out.append(_svg(d))
        elif kind == "table":
            out.append(_html_table(d["columns"], d["rows"]))
        elif kind == "alarms":
            out.append(_html_table(["Point", "Rule", "Severity", "Opened", "Acked"],
                                   [[a["point"], a["rule"], a["severity"],
                                     datetime.fromtimestamp(a["opened_at"], timezone.utc).strftime("%Y-%m-%d %H:%M"),
                                     "yes" if a["acked"] else "no"] for a in d["rows"]]) if d["rows"]
                       else "<p class=empty>No open alarms.</p>")
        elif kind == "energy":
            tot = d["totals"]
            out.append(f'<p class=big>{html.escape(_fmt(tot["kwh"]))} <small>kWh'
                       + (f' · cost {html.escape(_money(tot))}'
                          if tot["cost"] is not None or tot.get("cost_by_currency") else "") + "</small></p>")
            per = sorted({r.get("kwh_per_area_unit") for r in d["sites"] if r.get("kwh_per_area_unit")})
            one = len(per) <= 1  # one unit: in the head; several (ft² and m²): in each cell
            out.append(_html_table(["Site", "kWh", "Peak kW", _cost_head(tot), per[0] if len(per) == 1 else "kWh per area",
                                    "HDD", "CDD"],
                                   [[r["dis"], r["kwh"], r["peak_kw"], _cost_cell(r, tot),
                                     r["kwh_per_area"] if one or r["kwh_per_area"] is None
                                     else f"{_fmt(r['kwh_per_area'])} {r.get('kwh_per_area_unit') or ''}".strip(),
                                     r["hdd"], r["cdd"]]
                                    for r in d["sites"]]))
        elif kind == "faults":
            tot = d["totals"]
            out.append(f'<p class=big>{_fmt(tot["hours"])} <small>fault hours'
                       + (f' · cost {html.escape(_money(tot))}' + html.escape(_uncosted(tot))
                          if tot["cost"] is not None or tot.get("cost_by_currency") else "")
                       + "</small></p>")
            out.append(_html_table(["Rule", "Equip", "Site", "Hours", _cost_head(tot)],
                                   [[r["rule"], r["equip_dis"], r["site_dis"], r["hours"],
                                     _fault_cost(r) if r.get("cost") is None else _cost_cell(r, tot)]
                                    for r in d["rows"]]) if d["rows"] else "<p class=empty>No faults in this period.</p>")
        out.append("</section>")
    sites = v["scope"].get("sites") or []
    scope = f"{len(sites)} site{'s' if len(sites) != 1 else ''}" if sites else "all sites"
    return ("<!DOCTYPE html><html><head><meta charset=utf-8>"
            f"<title>{html.escape(v['name'])}</title><style>"
            "body{font:14px system-ui,sans-serif;color:#222;max-width:900px;margin:24px auto;padding:0 16px}"
            "h1{font-size:22px;margin:0}.meta{color:#666;margin:4px 0 20px}"
            ".tile{break-inside:avoid;border:1px solid #ddd;border-radius:6px;padding:12px 16px;margin:0 0 16px}"
            "h2{font-size:15px;margin:0 0 8px}.big{font-size:28px;margin:4px 0}.big small{font-size:14px;color:#666}"
            "table{border-collapse:collapse;width:100%;font-size:13px}th,td{text-align:left;padding:3px 8px;"
            "border-bottom:1px solid #eee}th{color:#555}.note,.legend,.empty{color:#666;font-size:12px}"
            ".error{color:#b00}@media print{body{margin:0}}"
            f"</style></head><body><h1>{html.escape(v['name'])}</h1>"
            f"<p class=meta>{html.escape(scope)} · {html.escape(_period(v))} · generated "
            f"{html.escape(v['generated_at'][:16].replace('T', ' '))} UTC</p>"
            + "".join(out) + "</body></html>")


def render_text(v: dict) -> str:
    lines = [v["name"], f"{_period(v)}, generated {v['generated_at'][:16].replace('T', ' ')} UTC", ""]
    for t in v["tiles"]:
        d = t["data"]
        lines.append(f"== {t.get('title') or t.get('name') or t.get('filter') or t['type']}")
        kind = d.get("kind")
        if kind == "kpi":
            lines.append(f"{_fmt(d.get('total'))} {d.get('unit') or ''}".rstrip())
            if d.get("rollup_says"):
                lines.append(f"  {d['rollup_says']}")
            lines += [f"  {r['dis']}: {_fmt(r['value'])}" + (f" [{_data_word(r)}]" if r.get("data_status") else "")
                      + (f" ({r['goal_result']})" if r.get("goal_result") else "") for r in d.get("rows", [])]
            if d.get("excluded_days"):
                lines.append(f"  {d['excluded_days']} partial days left out")
        elif kind == "table":
            lines += ["  " + " | ".join(_fmt(x) for x in r) for r in d["rows"][:50]]
        elif kind == "chart":
            lines.append(f"  (chart: {len(d.get('series', []))} series, {len(d.get('ts', []))} points; see HTML)")
        elif kind == "alarms":
            lines += [f"  {a['severity']}: {a['point']} - {a['message']}" for a in d["rows"]] or ["  no open alarms"]
        elif kind == "energy":
            lines.append(f"  {_fmt(d['totals']['kwh'])} kWh, cost {_money(d['totals'])}")
            lines += [f"  {r['dis']}: {_fmt(r['kwh'])} kWh, cost {_fmt(r['cost'])} {r.get('currency') or ''}".rstrip()
                      for r in d["sites"]]
        elif kind == "faults":
            lines.append(f"  {_fmt(d['totals']['hours'])} fault hours, cost {_money(d['totals'])}{_uncosted(d['totals'])}")
            lines += [f"  {r['rule']} on {r['equip_dis']}: {_fmt(r['hours'])} h, cost {_fmt(_fault_cost(r))}"
                      for r in d["rows"][:20]]
        elif kind == "error":
            lines.append(f"  error: {d['error']}")
        lines.append("")
    return "\n".join(lines)


def send_report(app, d: dict) -> dict:
    from baler import mailer

    v = view(app, d)
    to = [a.strip() for a in (d.get("report_to") or "").split(",") if a.strip()]
    err = None
    try:
        mailer.send(to, f"{d['name']} ({_period(v)})", render_text(v), html=render_html(v))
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
        threading.Thread(target=send_report, args=(app, d), name="report", daemon=True).start()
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


def register(app) -> None:
    from baler.single import access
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
            send_json(h, 200, [d for d in dashboards(app) if mine(sc, d)])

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
                send_json(h, 200, sorted({str(r.get("dis")) for r in app.backend.read_filter("kpi and point", 5000, sc)
                                          if r.get("dis")}))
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
            send_json(h, 200, d)
            return
        rng = (query.get("range") or [None])[0]
        try:
            v = view(app, d, _list_arg(query, "sites"), _list_arg(query, "equips"), rng, sc) \
                if parts[2] in ("data", "report") else None
        except access.NotFound as exc:
            send_json(h, 404, {"error": str(exc)})
            return
        if parts[2] == "data":
            send_json(h, 200, v)
        elif parts[2] == "report":
            page = render_html(v).encode()
            h.send_response(200)
            h.send_header("Content-Type", "text/html; charset=utf-8")
            h.send_header("Content-Length", str(len(page)))
            h.send_header("Content-Security-Policy", "default-src 'none'; style-src 'unsafe-inline'; img-src data:")
            h.end_headers()
            h.wfile.write(page)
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
