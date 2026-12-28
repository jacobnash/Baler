"""
Whether a building was open on days a meter alone can't tell from a closure (#608).

A deep real cut (a retrofit, a new setback) takes working days down to weekend use, and the baseline asks whether the
building was closed (baler.single.mv, _closure). An admin who knows it was open and occupied records that here, with a
note; the baseline then gives its normal result for those days and says who confirmed it and when.

    GET    /energy/open?site=              the records of one site, or of every site you reach. Any role
    POST   /energy/open {site, from, to?, note}        (admin)
    DELETE /energy/open/<id>                           (admin)

Dates are inclusive, on the site's clock. A day the site calendar has as closed can't be recorded as open, nor can one
that isn't over. Every record added or deleted is in the administration audit.
"""

from __future__ import annotations

import datetime as dt
import time

from baler.single import ranges, site_calendar

MAX_NOTE = 500


def records(app, site: str | None = None) -> list[dict]:
    with app.pool.connection() as conn:
        rows = conn.execute("SELECT id, site_ref, start_date, end_date, note, created_by, created_at FROM occupancy_records "
                            "WHERE (? IS NULL OR site_ref = ?) ORDER BY site_ref, start_date, id", (site, site)).fetchall()
    zones = {s: ranges.zone_of(app, [s]) for s in {r[1] for r in rows}}
    return [{"id": r[0], "site": r[1], "from": r[2], "to": r[3], "note": r[4], "by": r[5], "at": ranges.iso(r[6], zones[r[1]])}
            for r in rows]


def days(rows: list[dict]) -> set[str]:
    """Every day the records cover, YYYY-MM-DD."""
    out = set()
    for r in rows:
        a, b = dt.date.fromisoformat(r["from"]), dt.date.fromisoformat(r["to"])
        out.update((a + dt.timedelta(days=i)).isoformat() for i in range((b - a).days + 1))
    return out


def says(r: dict) -> str:
    """One record in words, for the baseline and the savings report."""
    when = r["from"] if r["from"] == r["to"] else f"{r['from']} to {r['to']}"
    return f"{when}: confirmed open and occupied by {r.get('by') or 'an admin'} on {r['at'][:10]}. Note: {r['note']}"


def add(app, req: dict, who: str | None, sc=None) -> dict:
    # the site and the dates are checked as a calendar entry's are
    e = site_calendar.clean(app, {**req, "kind": "closed", "label": None}, sc)
    note = req.get("note")
    if not isinstance(note, str) or not note.strip():
        raise ValueError("say how you know the building was open (note)")
    if len(note.strip()) > MAX_NOTE:
        raise ValueError(f"the note is at most {MAX_NOTE} characters")
    today = ranges.resolve(app, "today", [e["site"]])["first"]
    if e["to"] >= today:
        raise ValueError(f"only days that are over can be recorded: {e['to']} isn't over at the site")
    cal = site_calendar.days(app, e["site"])
    shut = sorted(d for d in days([e]) if (cal.get(d) or {}).get("kind") == "closed")
    if shut:
        raise ValueError(f"the site calendar has {shut[0]} as closed: delete that entry first if the building was open")
    with app.pool.connection() as conn, conn.transaction():
        rid = conn.execute("INSERT INTO occupancy_records (site_ref, start_date, end_date, note, created_by, created_at) "
                           "VALUES (?,?,?,?,?,?)", (e["site"], e["from"], e["to"], note.strip(), who, time.time())).lastrowid
    return next(r for r in records(app, e["site"]) if r["id"] == rid)


def register(app) -> None:
    from baler.single import access
    from baler.single.app import client_ip, json_body, require, send_json
    from baler.single.edit import _who as who_is

    @app.route("GET", "/energy/open")
    def get_open(h, app, path, query, body):
        claims = require(h, app)
        if not claims:
            return
        sc, site = access.scope(app, claims), (query.get("site") or [""])[0] or None
        if access.limited(sc) and site is not None and not sc.allows_site(site):
            send_json(h, 404, {"error": "no such site"})
            return
        rows = [r for r in records(app, site) if not access.limited(sc) or sc.allows_site(r["site"])]
        if claims.get("role") == "viewer":  # who recorded it: not to a viewer, as a calendar entry's
            rows = [{k: v for k, v in r.items() if k != "by"} for r in rows]
        send_json(h, 200, rows)

    @app.route("POST", "/energy/open")
    def post_open(h, app, path, query, body):
        claims = require(h, app, "admin")
        if not claims:
            return
        try:
            who = who_is(app, claims) or claims.get("sub")
            r = add(app, json_body(h), who, access.scope(app, claims))
        except (ValueError, TypeError) as exc:
            send_json(h, 400, {"error": str(exc)})
            return
        app.accounts.record(who, client_ip(h), "building recorded as open", r["site"], None, r)
        send_json(h, 200, r)

    @app.route("DELETE", "/energy/open/", "/energy/open/{n}")
    def del_open(h, app, path, query, body):
        claims = require(h, app, "admin")
        if not claims:
            return
        sc, rid = access.scope(app, claims), int(path.rstrip("/").rsplit("/", 1)[1])
        was = next((r for r in records(app) if r["id"] == rid and (not access.limited(sc) or sc.allows_site(r["site"]))), None)
        if was is None:
            send_json(h, 404, {"deleted": False, "error": "no such record"})
            return
        with app.pool.connection() as conn, conn.transaction():
            conn.execute("DELETE FROM occupancy_records WHERE id = ?", (rid,))
        app.accounts.record(who_is(app, claims) or claims.get("sub"), client_ip(h), "building open record deleted", was["site"], was, None)
        send_json(h, 200, {"deleted": True})
