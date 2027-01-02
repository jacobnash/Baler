"""
Downloads in open formats (#537): readings as CSV, and everything a customer owns as one zip file.

    GET /export/readings.csv?point=<id>&point=...&range=   the points' readings, a row each, oldest first: site,
                            equipment, point, time on the site's own clock with its offset, that zone's name, value,
                            unit and a note where a computed point's figures aren't trusted or current. Any role; an
                            account limited to some sites reads its own sites' points only
    GET /export/all.zip?site=    one site, or every site: the model, meters, readings, calendar, findings with their
                            history, notes, tariffs, and (every site) rules, calculations, dashboards and settings.
                            README.txt in it lists what is and isn't there. Admins only, one at a time, audited

Both are written as they are read, a point and a week at a time, so neither holds the readings in memory, a database
connection while the client reads, nor the record lock. LBNL's Primer on Organizational Use of EMIS (2nd ed., 2021)
asks that history export be verified before go-live. Energy figures, baselines and console results are downloaded by
the pages from the answer they already hold (static/app.js saveCsv).
"""

from __future__ import annotations

import csv
import io
import json
import re
import threading
import time
import zipfile
from datetime import datetime
from zoneinfo import ZoneInfo

from baler import haystack_api as ha
from baler.single import access, ranges

MAX_POINTS = 50  # points in one readings file
HEAD = ("Site", "Equipment", "Point", "Time (site's clock)", "Time zone", "Value", "Unit", "Note")
_ONE = threading.Lock()  # one whole export at a time


def text(v) -> str:
    """A cell of text: a spreadsheet would run one starting with = + - @ as a formula, so it gets a quote first."""
    s = "" if v is None else str(v)
    return "'" + s if s[:1] in ("=", "+", "-", "@", "\t", "\r") else s


def lines(rows) -> str:
    out = io.StringIO()
    csv.writer(out).writerows(rows)
    return out.getvalue()


def points_asked(app, sc, query: dict) -> list[dict]:
    """The records of the request's ?point= ids. access.NotFound for one that isn't there or isn't the caller's."""
    import openhay as oh

    refs = [str(p).lstrip("@") for p in query.get("point") or [] if p.strip()]
    if not refs:
        raise ValueError("choose at least one point: point=<id>")
    if len(refs) > MAX_POINTS:
        raise ValueError(f"at most {MAX_POINTS} points at a time")
    recs = app.backend.read_ids([oh.Ref(ha.uri_to_ref(access.to_uri(r))) for r in refs])
    for ref, rec in zip(refs, recs):
        if not rec or "point" not in rec or (access.limited(sc) and not sc.allows(access.to_uri(ref))):
            raise access.NotFound(f"no such point: {ref}")
    return recs


def names(app) -> dict[str, str]:
    """{ref id: name} of every site and equipment, for the rows that name them."""
    return {r["id"].id: str(r.get("dis") or r["id"].id) for r in app.backend.read_filter("site or equip", None)}


def _ref(v) -> str:
    return str(getattr(v, "id", "") or "")


def _note(rec: dict) -> str:
    if rec.get("sharedBy"):
        return "more than one record wrote this point's history"
    return str(rec.get("notTrusted") or rec.get("retired") or rec.get("switchedOff") or "")


def readings(app, rec: dict, dis: dict[str, str], start_ms: int | None = None, end_ms: int | None = None):
    """One point's rows over [start, end) as CSV text, a week at a time."""
    from baler.single import history as hist

    uri, zone = access.to_uri(_ref(rec["id"])), ranges.record_zone(app, rec)
    z = ZoneInfo(zone)
    with app.pool.connection() as conn:
        ends = conn.execute("SELECT first_ts, last_ts FROM points WHERE uri = ?", (uri,)).fetchone()
    if not ends or ends[0] is None:
        return
    a = ends[0] if start_ms is None else max(ends[0], start_ms)
    b = ends[1] + 1 if end_ms is None else min(ends[1] + 1, end_ms)
    lead = [text(dis.get(_ref(rec.get("siteRef")), "")), text(dis.get(_ref(rec.get("equipRef")), "")),
            text(rec.get("dis") or _ref(rec["id"]))]
    tail = [text(rec.get("unit")), text(_note(rec))]
    for week in range(a - a % hist.CHUNK_MS, b, hist.CHUNK_MS):
        with app.pool.connection() as conn:  # given back before the client is written to
            ts, vals = hist.read_arrays(conn, uri, max(a, week), min(b, week + hist.CHUNK_MS))
        if len(ts):
            yield lines([*lead, datetime.fromtimestamp(t / 1000, z).isoformat(), zone,
                         text(v) if isinstance(v, str) else v, *tail]
                        for t, v in zip(ts.tolist(), hist._as_list(vals)))


# ------------------------------------------------------------------ everything

NOT_INCLUDED = ("accounts, passwords, API keys and signing keys", "connections to controllers and other servers",
                "who is notified of alarms, and the alarm list itself (findings are included)",
                "saved console functions and jobs", "the audit trails",
                "each finding's frozen chart (the findings log spreadsheet has them)")
NOT_ONE_SITE = ("rules, calculations, dashboards and settings: they are shared by every site (export every site for them)",)


def _table(conn, sql: str, args=(), tz=None, times=(), each=None) -> str:
    """A query's rows as CSV, `times` (columns of epoch seconds) on the clock tz(row) gives. `each`: a function that
    takes each row (a dict) and returns it as written, with the same columns first (it may add some at the end)."""
    cur = conn.execute(sql, args)
    cols = [c[0] for c in cur.description]
    out = [cols]
    for r in cur.fetchall():
        d = dict(zip(cols, r))
        if each:
            d = each(d)
            if len(d) > len(out[0]):
                out[0] = list(d)
        out.append([ranges.iso(v, tz(d)) if k in times and v is not None else v if isinstance(v, (int, float)) else text(v)
                    for k, v in d.items()])
    return lines(out)


def _model_csv(recs: list[dict], dis: dict[str, str]) -> str:
    import openhay as oh

    def tags(r):
        return " ".join(sorted(k for k, v in r.items() if v is oh.MARKER))
    return lines([("Id", "Name", "Site", "Equipment", "Unit", "Kind", "Tags"),
                  *((text(_ref(r["id"])), text(r.get("dis")), text(dis.get(_ref(r.get("siteRef")), "")),
                     text(dis.get(_ref(r.get("equipRef")), "")), text(r.get("unit")), text(r.get("kind")), tags(r))
                    for r in recs)])


def write_all(app, out, site: str | None, who: str) -> None:
    """Write the zip to `out` as it is made. `site`: a site's ref id, or None for every site."""
    from baler.single import findings as fx
    from baler.single import occupancy, site_settings

    recs = [r for r in app.backend.read_filter("site or equip or point", None)
            if site is None or site in (_ref(r["id"]), _ref(r.get("siteRef")))]
    dis = names(app)
    sites = [r for r in recs if "site" in r]
    uris = [access.to_uri(_ref(r["id"])) for r in sites]
    args = (None, None) if site is None else (uris[0], uris[0])  # for (? IS NULL OR site = ?)
    zones: dict = {}

    def tz(d):
        s = d["site"]
        return zones[s] if s in zones else zones.setdefault(s, fx.site_tz(app, s))

    z = zipfile.ZipFile(out, "w", zipfile.ZIP_DEFLATED)
    try:
        skipped = NOT_INCLUDED + (() if site is None else NOT_ONE_SITE)
        # #628: an excursion note on a point deleted since has no site to be exported under: said, never silently dropped
        here = {access.to_uri(_ref(r["id"])) for r in (recs if site is None else app.backend.read_filter("point", None))}
        with app.pool.connection() as conn:
            gone = sum(1 for (p,) in conn.execute("SELECT point_uri FROM excursion_notes") if p not in here)
        if gone:
            skipped += (f"{gone} excursion note{'s' if gone != 1 else ''} on points deleted since",)
        z.writestr("README.txt", "\n".join([
            f"Baler export of {dis.get(site, site) if site else 'every site'}, made {ranges.iso(time.time(), tz({'site': uris[0] if site else None}))} by {who}.",
            "", "CSV files are UTF-8, with a heading row. Every time is on its site's own clock with the offset from UTC, and",
            "readings name the zone. The files are written one after another, so one made while Baler runs is not a single instant.", "",
            "model/model.json      every site, equipment and point with all tags (a Haystack grid in Hayson)",
            "model/*.csv           the same as tables: sites, equipment, meters, points", "readings/<site>.csv   every stored reading of each point, with its unit",
            "calendar.csv          closed days and holidays", "occupancy.csv         days a building was confirmed open", "budgets.csv           yearly energy budgets", "findings.csv, finding_history.csv, shift_notes.csv, excursion_notes.csv", "tariffs.json",
            *(() if site else ("rules.json, calculations.json, dashboards.json, settings.json",)),
            "", "Not included:", *(f"- {x}" for x in skipped), ""]))
        with z.open("model/model.json", "w") as f:
            for piece in ha._stream_hayson(ha._rows_grid(recs)):
                f.write(piece.encode())
        for name, some in (("sites", sites), ("equipment", [r for r in recs if "equip" in r]),
                           ("meters", [r for r in recs if "equip" in r and "meter" in r]),
                           ("points", [r for r in recs if "point" in r])):
            z.writestr(f"model/{name}.csv", _model_csv(some, dis))
        opened = occupancy.records(app, site)
        made = {}  # read whole, then written: a slow client never holds the connection
        gate = fx.withheld_gate(app)

        def withheld(d):  # #408: an export is a record: the row kept, said withheld, with no advice and no cost
            d = fx.withhold(app, [d], gate)[0]
            return {**d, "withheld": d["withheld"] or ""}
        with app.pool.connection() as conn:
            cal = conn.execute("SELECT site_ref, start_date, end_date, kind, label FROM site_calendar ORDER BY 1, 2").fetchall()
            made["calendar.csv"] = (lines([("Site", "From", "To", "Kind", "Label"), *(
                [text(dis.get(r[0], r[0])), r[1], r[2], r[3], text(r[4])] for r in cal if site in (None, r[0]))]))
            made["occupancy.csv"] = lines([("Site", "From", "To", "Note", "By", "Recorded"), *(
                [text(dis.get(r["site"], r["site"])), r["from"], r["to"], text(r["note"]), text(r["by"]), r["at"]] for r in opened)])
            made["budgets.csv"] = lines([("Site", "Year", "kWh", "Cost", "Currency"), *(
                [text(dis.get(s, s)), y, k, c, cur] for s, y, k, c, cur in conn.execute(
                    "SELECT site_ref, year, kwh, cost, currency FROM site_budgets ORDER BY 1, 2") if site in (None, s))])
            made["findings.csv"] = (_table(conn, "SELECT " + ", ".join(fx.COLS) + " FROM findings WHERE (? IS NULL OR site = ?) ORDER BY site, number",
                                              args, tz, ("snooze_until", "due_at", "first_seen", "last_seen", "fixed_at",
                                                         "verified_at", "created_at", "updated_at"), withheld))
            made["finding_history.csv"] = (_table(
                conn, "SELECT f.site, f.number, e.at, e.who, e.action, e.from_state, e.to_state, e.note FROM finding_events e JOIN findings f "
                "ON f.id = e.finding_id WHERE (? IS NULL OR f.site = ?) ORDER BY f.site, f.number, e.at, e.id", args, tz, ("at",)))
            made["shift_notes.csv"] = (_table(conn, "SELECT site, at, who, text, dismissed_at, dismissed_by FROM shift_notes "
                                                 "WHERE (? IS NULL OR site = ?) ORDER BY site, at", args, tz, ("at", "dismissed_at")))
            named = {access.to_uri(_ref(r["id"])): r for r in recs if "point" in r}
            made["excursion_notes.csv"] = (lines([("Site", "Point", "Excursion began", "Cause", "Action taken", "Who", "Noted"), *(
                [text(dis.get(_ref(named[p].get("siteRef")), "")), text(named[p].get("dis")), *(ranges.iso(t, ranges.record_zone(app, named[p])) for t in (at / 1000,)),
                 text(c), text(a), text(w), ranges.iso(n, ranges.record_zone(app, named[p]))]
                for p, at, c, a, w, n in conn.execute("SELECT point_uri, at_ms, cause, action, who, noted_at FROM excursion_notes ORDER BY id")
                if p in named)]))
            ids = {_ref(r["id"]) for r in sites}
            on = [r for r in conn.execute("SELECT site_ref, tariff_id FROM site_tariffs") if site is None or r[0] in ids]
            used = {t for _s, t in on}
            if site is not None and not on:  # #628: a site with no tariff of its own is priced at the default
                used |= {i for (i,) in conn.execute("SELECT id FROM tariffs WHERE is_default = 1")}
            tariffs = [{"id": i, **json.loads(b), "default": bool(d), "sites": [s for s, t in on if t == i]}
                       for i, b, d in conn.execute("SELECT id, body, is_default FROM tariffs") if site is None or i in used]
            whole = {} if site else {
                "rules": [dict(zip(("id", "name", "filter", "code", "severity", "enabled"), r)) for r in conn.execute(
                    "SELECT id, name, filter, code, severity, enabled FROM rules ORDER BY name")],
                "calculations": [{"id": i, "name": n, "version": v, "enabled": bool(e), "definition": json.loads(d)}
                                 for i, n, v, e, d in conn.execute(
                    "SELECT c.id, c.name, c.version, c.enabled, v.definition FROM calcs c JOIN calc_versions v ON "
                    "v.calc_id = c.id AND v.version = c.version ORDER BY c.id")],
                "dashboards": [{"id": i, "name": n, "scope": json.loads(s), "range": r, "tiles": json.loads(t)} for i, n, s, r, t in
                               conn.execute("SELECT id, name, scope, range, tiles FROM dashboards ORDER BY name")]}
        for name, body in made.items():
            z.writestr(name, body)
        if not site:
            whole["settings"] = {k: site_settings.get(app, k) for k in site_settings.DEFAULTS}
        for name, body in (("tariffs", tariffs), *whole.items()):
            z.writestr(f"{name}.json", json.dumps(body, indent=1, default=str))
        by_site: dict[str, list] = {}
        for r in recs:
            if "point" in r:
                by_site.setdefault(_ref(r.get("siteRef")), []).append(r)
        for i, (s, points) in enumerate(sorted(by_site.items())):
            name = re.sub(r"[^A-Za-z0-9_-]+", "-", dis.get(s, "no site")).strip("-") or "site"
            with z.open(f"readings/{i + 1:03d}-{name}.csv", "w", force_zip64=True) as f:
                f.write(lines([HEAD]).encode())
                for rec in points:
                    for piece in readings(app, rec, dis):
                        f.write(piece.encode())
    except BaseException:
        z.fp = None  # no closing index: a file cut short must not open as if it were whole
        raise
    z.close()


# ------------------------------------------------------------------ routes

def _begin(h, ctype: str, name: str) -> None:
    """The head of an answer whose length isn't known: its end is the connection's (as a long hisRead's is)."""
    h.close_connection = True
    h.send_response(200)
    h._baler_sent = True
    h.send_header("Content-Type", ctype)
    h.send_header("Content-Disposition", f'attachment; filename="{name}"')
    h.send_header("Cache-Control", "no-store")
    h.send_header("X-Content-Type-Options", "nosniff")
    h.end_headers()


def register(app) -> None:
    from baler.single.app import _actor, _audit, require, send_json

    @app.route("GET", "/export/readings.csv")
    def get_readings(h, app, path, query, body):
        claims = require(h, app)
        if not claims:
            return
        try:
            recs = points_asked(app, access.scope(app, claims), query)
        except access.NotFound as exc:
            send_json(h, 404, {"error": str(exc)})
            return
        rng = (query.get("range") or ["pastWeek"])[0].replace(",", "..")
        spans = [ranges.resolve(app, rng, [_ref(r["siteRef"])] if r.get("siteRef") else None) for r in recs]  # each on its site's clock
        dis = names(app)
        _begin(h, "text/csv; charset=utf-8", f"readings-{spans[0]['first']}-to-{spans[0]['last']}.csv")
        h.wfile.write(("\ufeff" + lines([HEAD])).encode())  # the mark a spreadsheet knows UTF-8 by (°F)
        try:
            for rec, s in zip(recs, spans):
                for piece in readings(app, rec, dis, int(s["start"] * 1000), int(s["end"] * 1000)):
                    h.wfile.write(piece.encode())
        except Exception:  # the answer has started: said in the file, or it would read as whole
            h.wfile.write(b"INCOMPLETE: the server stopped before the end of this file\r\n")
            raise

    @app.route("GET", "/export/all.zip")
    def get_all(h, app, path, query, body):
        claims = require(h, app, "admin")
        if not claims:
            return
        site = (query.get("site") or [""])[0].lstrip("@") or None
        if site:
            site = next((s["id"] for s in access.all_sites(app) if s["uri"] == access.to_uri(site)), None)
            if site is None:
                send_json(h, 404, {"error": "no such site"})
                return
        if not _ONE.acquire(blocking=False):
            send_json(h, 503, {"error": "another export is being made: try again when it is done"})
            return
        try:
            _audit(h, app, claims, "data exported", site or "every site")
            _begin(h, "application/zip", f"baler-export-{datetime.now(ZoneInfo(ranges.zone_of(app, [site] if site else None))).date()}.zip")
            write_all(app, h.wfile, site, _actor(app, claims))
        finally:
            _ONE.release()
