"""The inspections and verifications each building or system must have (#518): how often, the last one with its result
and certificate, and when the next is due.

    GET    /inspections[?site=]     every one at the sites the caller reaches, soonest due first
    POST   /inspections             {site, record?, kind, interval_months, source}: add one; with id, change that one
    POST   /inspections/<n>/done    {date, result, certificate?}: one was carried out; every earlier one is kept
    DELETE /inspections/<n>         remove one with its results (admins)

The interval is the site's own decision, kept with where it comes from (`source`). Baler suggests none: which rules a
building is under is for the people who answer for it. NHS England's HTM 03-01 Part A (2021) has critical ventilation
verified yearly; Swedish ventilation inspection is every 3 years for schools and preschools."""

from __future__ import annotations

import datetime as dt
import time
from zoneinfo import ZoneInfo

SCHEMA = ("""CREATE TABLE IF NOT EXISTS inspections (
    id INTEGER PRIMARY KEY AUTOINCREMENT, site_uri TEXT NOT NULL, record_uri TEXT, kind TEXT NOT NULL,
    interval_months INTEGER NOT NULL, source TEXT NOT NULL, updated_by TEXT, updated_at REAL)""",
          """CREATE TABLE IF NOT EXISTS inspection_results (
    id INTEGER PRIMARY KEY AUTOINCREMENT, inspection_id INTEGER NOT NULL, date TEXT NOT NULL, result TEXT NOT NULL,
    certificate TEXT, recorded_by TEXT, recorded_at REAL)""")
RESULTS = ("passed", "passed with remarks", "failed")
SOON_DAYS = 30


def add_months(d: dt.date, n: int) -> dt.date:
    """The same day `n` months on; the month's last day when it has no such day."""
    y, m = divmod(d.year * 12 + d.month - 1 + n, 12)
    last = (dt.date(y + (m == 11), (m + 1) % 12 + 1, 1) - dt.timedelta(days=1)).day
    return dt.date(y, m + 1, min(d.day, last))


def listing(app, sc, claims: dict, site: str | None = None, now: float | None = None) -> list[dict]:
    """Each with its results, newest first, its due date and state: overdue, soon, later, or never (none recorded)."""
    from baler import haystack_api as ha
    from baler.single import access
    from baler.single import findings as fx

    with app.pool.connection() as conn:
        rows = conn.execute("SELECT id, site_uri, record_uri, kind, interval_months, source FROM inspections "
                            "WHERE (? IS NULL OR site_uri = ?) ORDER BY id", (site, site)).fetchall()
        done: dict[int, list] = {}
        for i, *r in conn.execute("SELECT inspection_id, date, result, certificate, recorded_by FROM inspection_results "
                                  "ORDER BY date DESC, id DESC"):
            done.setdefault(i, []).append(dict(zip(("date", "result", "certificate", "by"), r)))
    rows = [r for r in rows if not access.limited(sc) or r[1] in sc.sites]
    names = fx._records(app, list({u for r in rows for u in r[1:3] if u}))
    out = []
    for i, s, rec, kind, months, source in rows:
        results = done.get(i, [])
        if claims.get("role") == "viewer":  # who recorded it: not to a viewer, as /calendar
            results = [{k: v for k, v in r.items() if k != "by"} for r in results]
        today = dt.datetime.fromtimestamp(now or time.time(), ZoneInfo(fx.site_tz(app, s))).date()
        due = add_months(dt.date.fromisoformat(results[0]["date"]), months) if results else None
        state = ("never" if due is None else "overdue" if due < today
                 else "soon" if (due - today).days <= SOON_DAYS else "later")
        out.append({"id": i, "site": ha.uri_to_ref(s), "site_dis": fx._dis(names.get(s), "a deleted site"),
                    "record": ha.uri_to_ref(rec) if rec else None, "record_dis": fx._dis(names.get(rec), "deleted equipment") if rec else "the building",
                    "kind": kind, "interval_months": months, "source": source, "results": results,
                    "due": due.isoformat() if due else None, "state": state})
    return sorted(out, key=lambda r: (r["due"] or "", r["site_dis"].lower(), r["id"]))


def register(app) -> None:
    from baler.single import access, edit
    from baler.single.app import client_ip, json_body, require, send_json, text

    with app.pool.connection() as conn:
        for sql in SCHEMA:
            conn.execute(sql)

    def existing(claims, sc, n: int) -> dict | None:
        return next((r for r in listing(app, sc, claims) if r["id"] == n), None)

    @app.route("GET", "/inspections")
    def get_list(h, app, path, query, body):
        claims = require(h, app)
        if not claims:
            return
        sc, site = access.scope(app, claims), (query.get("site") or [""])[0].strip()
        if site and access.limited(sc) and not sc.allows_site(site):
            send_json(h, 404, {"error": "no such site"})
            return
        send_json(h, 200, listing(app, sc, claims, access.to_uri(site) if site else None))

    @app.route("POST", "/inspections")
    def post_one(h, app, path, query, body):
        claims = require(h, app, "operator")
        if not claims:
            return
        req, sc, who = json_body(h), access.scope(app, claims), edit._who(app, claims)
        n, kind, source, months = req.get("id"), text(req, "kind"), text(req, "source"), req.get("interval_months")
        try:
            site = access.the_sites(app, sc, [req.get("site")])[0]
        except access.NotFound as exc:
            send_json(h, 404, {"error": str(exc)})
            return
        rec = edit._uri(req.get("record")) if req.get("record") else None
        if req.get("record") and (rec is None or not sc.allows(rec) or rec not in access._members(app, (site,))):
            send_json(h, 404, {"error": "no such equipment at this site"})
            return
        if n is not None and (type(n) is not int or existing(claims, sc, n) is None):
            send_json(h, 404, {"error": "no such inspection"})
            return
        if not kind or len(kind) > 200:
            send_json(h, 400, {"error": "say what is inspected (kind), in up to 200 characters"})
            return
        if type(months) is not int or not 1 <= months <= 600:
            send_json(h, 400, {"error": "interval_months is a whole number of months, 1 to 600"})
            return
        if not source or len(source) > 300:
            send_json(h, 400, {"error": "say where the interval comes from (source): the rule, contract or decision, in up to 300 characters"})
            return
        vals = (site, rec if rec != site else None, kind, months, source, who, time.time())
        with app.pool.connection() as conn, conn.transaction():
            if n is None:
                n = conn.execute("INSERT INTO inspections (site_uri, record_uri, kind, interval_months, source, updated_by, "
                                 "updated_at) VALUES (?,?,?,?,?,?,?)", vals).lastrowid
                was = None
            else:
                was = conn.execute("SELECT kind, interval_months, source FROM inspections WHERE id = ?", (n,)).fetchone()
                conn.execute("UPDATE inspections SET site_uri = ?, record_uri = ?, kind = ?, interval_months = ?, source = ?, "
                             "updated_by = ?, updated_at = ? WHERE id = ?", (*vals, n))
        app.accounts.record(who, client_ip(h), "inspection changed" if was else "inspection added", site,
                            dict(zip(("kind", "months", "source"), was)) if was else None,
                            {"id": n, "kind": kind, "months": months, "source": source})
        send_json(h, 200, existing(claims, sc, n))

    @app.route("POST", "/inspections/", "/inspections/{n}/done")
    def post_done(h, app, path, query, body):
        claims = require(h, app, "operator")
        if not claims:
            return
        sc, who = access.scope(app, claims), edit._who(app, claims)
        one = existing(claims, sc, int(path.strip("/").split("/")[1]))
        if one is None:
            send_json(h, 404, {"error": "no such inspection"})
            return
        from baler.single import findings as fx

        req = json_body(h)
        result, cert = text(req, "result"), text(req, "certificate")
        try:
            day = dt.date.fromisoformat(text(req, "date"))
        except ValueError:
            send_json(h, 400, {"error": "date is the day it was carried out, YYYY-MM-DD"})
            return
        today = dt.datetime.fromtimestamp(time.time(), ZoneInfo(fx.site_tz(app, access.to_uri(one["site"])))).date()
        if not dt.date(1950, 1, 1) <= day <= today:
            send_json(h, 400, {"error": "the day it was carried out can't be in the future, or before 1950"})
            return
        if result not in RESULTS:
            send_json(h, 400, {"error": "result is one of: " + ", ".join(RESULTS)})
            return
        if len(cert) > 500:
            send_json(h, 400, {"error": "certificate is its number, or a link to it, in up to 500 characters"})
            return
        with app.pool.connection() as conn:
            conn.execute("INSERT INTO inspection_results (inspection_id, date, result, certificate, recorded_by, recorded_at) "
                         "VALUES (?,?,?,?,?,?)", (one["id"], day.isoformat(), result, cert or None, who, time.time()))
        app.accounts.record(who, client_ip(h), "inspection result recorded", access.to_uri(one["site"]), None,
                            {"id": one["id"], "kind": one["kind"], "date": day.isoformat(), "result": result})
        send_json(h, 200, existing(claims, sc, one["id"]))

    @app.route("DELETE", "/inspections/", "/inspections/{n}")
    def delete_one(h, app, path, query, body):
        claims = require(h, app, "admin")
        if not claims:
            return
        one = existing(claims, access.scope(app, claims), int(path.strip("/").split("/")[1]))
        if one is None:
            send_json(h, 404, {"error": "no such inspection"})
            return
        with app.pool.connection() as conn, conn.transaction():
            conn.execute("DELETE FROM inspection_results WHERE inspection_id = ?", (one["id"],))
            conn.execute("DELETE FROM inspections WHERE id = ?", (one["id"],))
        app.accounts.record(edit._who(app, claims), client_ip(h), "inspection deleted", access.to_uri(one["site"]), one, None)
        send_json(h, 200, {"deleted": one["id"]})
