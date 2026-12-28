"""Each site's operating calendar (QA portfolio audit 2): the days a building isn't in its normal use.

    closed    the building is shut or nearly so: a school's breaks, a plant shutdown, a refit
    holiday   a public holiday: the building runs as on a weekend day

Entries are inclusive local dates, entered by hand or sent as a list (an import from a school's term
dates or a holiday table). One calendar is read by:

- the energy baseline (baler.single.mv): a holiday is a weekend-type day; a closed day is its own day
  type when the baseline has enough of them, and otherwise is left out of the fit and of the report's
  comparison, and said so. Without it the school's March break read as a 41 % saving;
- time-of-use rates: a "weekdays" period doesn't apply on a holiday or a closed day;
- rules: occupied() is false on a closed day or a holiday.

The BACnet schedule editor (baler.single.writes) doesn't read it yet: a controller's own exception
schedule still has to be written there.
"""

from __future__ import annotations

import datetime as dt
import time

# AUTOINCREMENT: an id is never handed out twice. An entry is shown and deleted by its id: a reused id would let a
# delete sent from a page opened before the entry it named was deleted remove a newer entry (#437)
SCHEMA = """CREATE TABLE IF NOT EXISTS site_calendar (
    id INTEGER PRIMARY KEY AUTOINCREMENT, site_ref TEXT NOT NULL, start_date TEXT NOT NULL, end_date TEXT NOT NULL,
    kind TEXT NOT NULL, label TEXT, created_by TEXT, created_at REAL)"""
KINDS = ("closed", "holiday")
MAX_DAYS = 400  # one entry: a year's closure at most (a long refit is a few entries)


def _date(v, what: str) -> dt.date:
    if not isinstance(v, str):
        raise TypeError(f"{what} is a date, YYYY-MM-DD")
    try:
        return dt.date.fromisoformat(v.strip())
    except ValueError:
        raise ValueError(f"{what} is a date, YYYY-MM-DD: {v!r} isn't one") from None


def clean(app, req: dict, sc=None) -> dict:
    """An entry from a request, checked: {site, from, to?, kind, label?}; `to` defaults to `from`.
    `sc`: the caller's scope; a site outside it reads as one that isn't there."""
    from baler.single import access

    if not isinstance(req, dict):
        raise TypeError("a calendar entry is {site, from, to, kind, label}")
    site = req.get("site")
    if not isinstance(site, str) or not site.strip():
        raise ValueError("site is required: the site's id")
    site = site.strip()
    if site not in {r["id"].id for r in app.backend.read_filter("site", 5000)} or (
            access.limited(sc) and not sc.allows_site(site)):
        raise ValueError(f"no such site: {site}")
    a = _date(req.get("from"), "from")
    b = _date(req.get("to") if req.get("to") not in (None, "") else req.get("from"), "to")
    if b < a:
        raise ValueError(f"to ({b}) is before from ({a})")
    if (b - a).days + 1 > MAX_DAYS:
        raise ValueError(f"one entry covers at most {MAX_DAYS} days; split a longer closure")
    kind = req.get("kind")
    if kind not in KINDS:
        raise ValueError("kind is closed (the building isn't in normal use) or holiday (run as a weekend day)")
    label = req.get("label")
    if label is not None and not isinstance(label, str):
        raise TypeError("label must be text")
    return {"site": site, "from": a.isoformat(), "to": b.isoformat(), "kind": kind, "label": (label or "").strip()[:200]}


def add(app, entries: list[dict], who: str | None, sc=None) -> list[dict]:
    """Checks every entry first: one bad entry adds none of them."""
    rows = [clean(app, e, sc) for e in entries]
    out = []
    with app.pool.connection() as conn, conn.transaction():
        for r in rows:
            cur = conn.execute("INSERT INTO site_calendar (site_ref, start_date, end_date, kind, label, created_by, "
                               "created_at) VALUES (?,?,?,?,?,?,?)",
                               (r["site"], r["from"], r["to"], r["kind"], r["label"], who, time.time()))
            out.append({"id": cur.lastrowid, **r})
    return out


def entries(app, site: str | None = None) -> list[dict]:
    q = "SELECT id, site_ref, start_date, end_date, kind, label, created_by FROM site_calendar"
    args = ()
    if site:
        q, args = q + " WHERE site_ref = ?", (site,)
    with app.pool.connection() as conn:
        rows = conn.execute(q + " ORDER BY site_ref, start_date, id", args).fetchall()
    return [{"id": r[0], "site": r[1], "from": r[2], "to": r[3], "kind": r[4], "label": r[5] or "",
             "created_by": r[6]} for r in rows]


def create(conn) -> None:
    """The table; and once, on a file from before #437, rebuilt with AUTOINCREMENT (db._autoincrement: one
    transaction, every row, index and trigger kept), its sequence started past the largest id it holds. Nothing
    else stores an entry's id. An id deleted before the upgrade is not known any more: it may be given out once."""
    from baler.single.db import _autoincrement

    conn.execute(SCHEMA)
    _autoincrement(conn, "site_calendar", ["SELECT seq FROM sqlite_sequence WHERE name = 'site_calendar'"])


def delete(app, entry_id: int) -> bool:
    """False when no entry has the id (deleted already): nothing is removed, never another entry."""
    with app.pool.connection() as conn, conn.transaction():
        return conn.execute("DELETE FROM site_calendar WHERE id = ?", (entry_id,)).rowcount > 0


def days(app, site: str) -> dict[str, dict]:
    """Every calendar day of the site: {"YYYY-MM-DD": {"kind", "label"}}; closed wins over holiday."""
    out: dict[str, dict] = {}
    for e in entries(app, site):
        d, b = dt.date.fromisoformat(e["from"]), dt.date.fromisoformat(e["to"])
        while d <= b:
            k = d.isoformat()
            if k not in out or e["kind"] == "closed":
                out[k] = {"kind": e["kind"], "label": e["label"]}
            d += dt.timedelta(days=1)
    return out


def off_days(app, sites: list[str]) -> dict[str, list[str]]:
    """Each site's days that aren't normal working days (closed or holiday), for TOU and rules."""
    return {s: sorted(days(app, s)) for s in sites}


def register(app) -> None:
    from baler.single import access
    from baler.single.app import client_ip, json_body, require, send_json

    with app.pool.connection() as conn:
        create(conn)

    @app.route("GET", "/calendar")
    def get_cal(h, app, path, query, body):
        claims = require(h, app)
        if claims:
            sc = access.scope(app, claims)
            site = (query.get("site") or [""])[0] or None
            if access.limited(sc) and site is not None and not sc.allows_site(site):
                send_json(h, 404, {"error": "no such site"})
                return
            rows = [r for r in entries(app, site) if not access.limited(sc) or sc.allows_site(r.get("site"))]
            if claims.get("role") == "viewer":  # who added an entry (an email): not to a viewer, as /jobs
                rows = [{k: v for k, v in r.items() if k != "created_by"} for r in rows]
            send_json(h, 200, rows)

    @app.route("POST", "/calendar")
    def post_cal(h, app, path, query, body):
        claims = require(h, app, "operator")  # those who run the building know when it is shut (#560)
        if not claims:
            return
        req = json_body(h, allow_list=True)
        items = req if isinstance(req, list) else (req.get("entries") if "entries" in req else [req])
        if not isinstance(items, list) or not items:
            send_json(h, 400, {"error": "send an entry {site, from, to, kind, label}, or a list of them"})
            return
        try:
            from baler.single.edit import (
                _who as who_is,  # a key by its name, never its id
            )
            who = who_is(app, claims) or claims.get("sub")
            added = add(app, items, who, access.scope(app, claims))
            for r in added:
                app.accounts.record(who, client_ip(h), "calendar entry added", r["site"], None, r)
            send_json(h, 200, {"added": added})
        except (ValueError, TypeError) as exc:
            send_json(h, 400, {"error": str(exc)})

    @app.route("DELETE", "/calendar/", "/calendar/{n}")
    def del_cal(h, app, path, query, body):
        claims = require(h, app, "operator")
        if not claims:
            return
        tail = path.rstrip("/").rsplit("/", 1)[1]
        if not tail.isdigit():
            send_json(h, 400, {"error": "DELETE /calendar/<entry id>"})
            return
        sc = access.scope(app, claims)
        # one at a site the caller can't reach reads as one that isn't there
        was = next((r for r in entries(app) if r["id"] == int(tail)
                    and (not access.limited(sc) or sc.allows_site(r["site"]))), None)
        ok = was is not None and delete(app, was["id"])
        if ok:
            from baler.single.edit import _who as who_is

            app.accounts.record(who_is(app, claims) or claims.get("sub"), client_ip(h), "calendar entry deleted",
                                was["site"], was, None)
        send_json(h, 200 if ok else 404, {"deleted": ok} if ok else {"deleted": False, "error": "no such entry"})
