"""Who to call about a building, by trade (#565): its caretaker, contractors and suppliers, with a phone and an email.

    GET    /contacts[?site=]   the contacts of one site, or of every site the caller reaches
    POST   /contacts           {site, trade, name, company?, phone?, email?, note?}: add one; with id, change that one
    DELETE /contacts/<n>       take one off

These are people's names and numbers. They are shown only to someone signed in who reaches the building: never to an
API key, never on a repair link's page, and in no export (the server's own backup holds them, as it holds everything).
The administration audit says who added, changed or removed a contact and for which trade, never the person's details.
Deleting a site deletes its contacts (edit.forget)."""

from __future__ import annotations

import re
import time

SCHEMA = """CREATE TABLE IF NOT EXISTS site_contacts (
    id INTEGER PRIMARY KEY AUTOINCREMENT, site_uri TEXT NOT NULL, trade TEXT NOT NULL, name TEXT NOT NULL, company TEXT,
    phone TEXT, email TEXT, note TEXT, updated_by TEXT, updated_at REAL)"""
FIELDS = {"trade": 80, "name": 200, "company": 200, "phone": 60, "email": 200, "note": 500}
_EMAIL = re.compile(r"[^@\s<>,;]+@[^@\s<>,;]+\.[^@\s<>,;]+")


def clean(req: dict) -> dict:
    from baler.single.app import text

    out = {k: text(req, k) for k in FIELDS}
    for k, most in FIELDS.items():
        if len(out[k]) > most:
            raise ValueError(f"{k} is at most {most} characters")
    if not out["trade"] or not out["name"]:
        raise ValueError("a contact needs a trade (caretaker, HVAC, electrical ...) and a name")
    if not out["phone"] and not out["email"]:
        raise ValueError("say how to reach them: a phone or an email")
    if out["email"] and not _EMAIL.fullmatch(out["email"]):
        raise ValueError("that email address can't be read: name@example.com")
    return out


def listing(app, sc, site: str | None = None) -> list[dict]:
    """The contacts of the sites the caller reaches (or of `site`, a URI already checked), by site, trade and name."""
    from baler import haystack_api as ha
    from baler.single import access

    with app.pool.connection() as conn:
        rows = conn.execute("SELECT id, site_uri, trade, name, company, phone, email, note FROM site_contacts "
                            "WHERE (? IS NULL OR site_uri = ?) ORDER BY site_uri, LOWER(trade), LOWER(name), id",
                            (site, site)).fetchall()
    return [{**dict(zip(("id", "site", *FIELDS), r)), "site": ha.uri_to_ref(r[1])} for r in rows
            if not access.limited(sc) or r[1] in sc.sites]


def register(app) -> None:
    from baler import haystack_api as ha
    from baler.single import access
    from baler.single.app import client_ip, json_body, require, send_json
    from baler.single.edit import _who

    with app.pool.connection() as conn:
        conn.execute(SCHEMA)

    def person(h, role=None) -> dict | None:
        """The caller's claims when they are a person signed in, else None after a refusal."""
        claims = require(h, app, role)
        if claims and (claims.get("kind") == "api_key" or claims.get("role") == "device"):
            send_json(h, 403, {"error": "contacts are people's details: they are for someone signed in, not for a key"})
            return None
        return claims

    def existing(sc, cid: int):
        return next((c for c in listing(app, sc) if c["id"] == cid), None)

    @app.route("GET", "/contacts")
    def get_contacts(h, app, path, query, body):
        claims = person(h)
        if not claims:
            return
        sc = access.scope(app, claims)
        site = (query.get("site") or [""])[0].strip()
        if site and access.limited(sc) and not sc.allows_site(site):
            send_json(h, 404, {"error": "no such site"})
            return
        send_json(h, 200, listing(app, sc, access.to_uri(site) if site else None))

    @app.route("POST", "/contacts")
    def post_contact(h, app, path, query, body):
        claims = person(h, "operator")
        if not claims:
            return
        req, sc, who = json_body(h), access.scope(app, claims), _who(app, claims)
        try:
            site = access.the_sites(app, sc, [req.get("site")])[0]
            new = clean(req)
        except access.NotFound as exc:
            send_json(h, 404, {"error": str(exc)})
            return
        except ValueError as exc:
            send_json(h, 400, {"error": str(exc)})
            return
        cid = req.get("id")
        if cid is not None and (type(cid) is not int or (existing(sc, cid) or {}).get("site") != ha.uri_to_ref(site)):
            send_json(h, 404, {"error": "no such contact at this site"})
            return
        vals = (*new.values(), who, time.time())
        with app.pool.connection() as conn, conn.transaction():
            if cid is None:
                cid = conn.execute("INSERT INTO site_contacts (trade, name, company, phone, email, note, updated_by, updated_at, "
                                   "site_uri) VALUES (?,?,?,?,?,?,?,?,?)", (*vals, site)).lastrowid
                what = "contact added"
            else:
                conn.execute("UPDATE site_contacts SET trade = ?, name = ?, company = ?, phone = ?, email = ?, note = ?, "
                             "updated_by = ?, updated_at = ? WHERE id = ?", (*vals, cid))
                what = "contact changed"
        app.accounts.record(who, client_ip(h), what, site, None, {"id": cid, "trade": new["trade"]})
        send_json(h, 200, existing(sc, cid))

    @app.route("DELETE", "/contacts/", "/contacts/{n}")
    def delete_contact(h, app, path, query, body):
        claims = person(h, "operator")
        if not claims:
            return
        was = existing(access.scope(app, claims), int(path.strip("/").split("/")[1]))
        if was is None:
            send_json(h, 404, {"error": "no such contact"})
            return
        with app.pool.connection() as conn:
            conn.execute("DELETE FROM site_contacts WHERE id = ?", (was["id"],))
        app.accounts.record(_who(app, claims), client_ip(h), "contact removed", access.to_uri(was["site"]),
                            {"id": was["id"], "trade": was["trade"]}, None)
        send_json(h, 200, {"deleted": was["id"]})
