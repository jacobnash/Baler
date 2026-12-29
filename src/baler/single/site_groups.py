"""Saved groups of buildings (#559): "my campus", "my stores", picked as one choice where several sites can be chosen.

    GET    /site-groups       the caller's own groups and the shared ones, each with the sites the caller reaches
    POST   /site-groups       {name, sites: [id, ...], shared?}: save one; with id, change that one
    DELETE /site-groups/<n>   remove one

A group is only a list of sites: it gives nobody access to any. A person limited to some sites sees a shared group as
the sites in it that are theirs, and not at all when none is; a group is changed or removed by whoever made it, or an
admin. Sharing one is for operators and admins."""

from __future__ import annotations

import json
import time

SCHEMA = """CREATE TABLE IF NOT EXISTS site_groups (
    id INTEGER PRIMARY KEY AUTOINCREMENT, name TEXT NOT NULL, sites TEXT NOT NULL, shared INTEGER NOT NULL DEFAULT 0,
    owner TEXT NOT NULL, updated_at REAL)"""
MOST = 1000  # groups one person may keep


def _me(claims: dict) -> str:
    return str(claims.get("sub"))  # whose group it is: an id to match, shown to nobody


def listing(app, claims: dict, sc) -> list[dict]:
    from baler import haystack_api as ha
    from baler.single import access

    with app.pool.connection() as conn:
        rows = conn.execute("SELECT id, name, sites, shared, owner FROM site_groups WHERE owner = ? OR shared = 1 "
                            "ORDER BY LOWER(name), id", (_me(claims),)).fetchall()
    there = {access.to_uri(s["id"]) for s in access.all_sites(app)} if rows else set()  # one deleted since is left out
    out = []
    for i, name, sites, shared, owner in rows:
        mine = owner == _me(claims)
        got = [s for s in json.loads(sites) if s in there and (not access.limited(sc) or s in sc.sites)]
        if got or mine:
            out.append({"id": i, "name": name, "sites": [ha.uri_to_ref(s) for s in got], "shared": bool(shared), "mine": mine,
                        "can_change": mine or claims.get("role") == "admin"})
    return out


def register(app) -> None:
    from baler.single import access
    from baler.single.app import json_body, require, send_json, text

    with app.pool.connection() as conn:
        conn.execute(SCHEMA)

    def changeable(claims, sc, gid) -> bool:
        return any(g["id"] == gid and g["can_change"] for g in listing(app, claims, sc))

    @app.route("GET", "/site-groups")
    def get_groups(h, app, path, query, body):
        claims = require(h, app)
        if claims:
            send_json(h, 200, listing(app, claims, access.scope(app, claims)))

    @app.route("POST", "/site-groups")
    def post_group(h, app, path, query, body):
        claims = require(h, app)
        if not claims:
            return
        req, sc, me = json_body(h), access.scope(app, claims), _me(claims)
        name, sites, gid = text(req, "name"), req.get("sites"), req.get("id")
        if not name or len(name) > 100:
            send_json(h, 400, {"error": "name the group, in up to 100 characters"})
            return
        if not isinstance(sites, list) or not sites or len(sites) > 1000:
            send_json(h, 400, {"error": "sites is a list of 1 to 1000 site ids"})
            return
        if req.get("shared") and claims.get("role") not in ("admin", "operator"):
            send_json(h, 403, {"error": "an operator or admin shares a group; you can keep it for yourself"})
            return
        try:
            uris = access.the_sites(app, sc, sites)
        except access.NotFound as exc:
            send_json(h, 404, {"error": str(exc)})
            return
        if gid is not None and (type(gid) is not int or not changeable(claims, sc, gid)):
            send_json(h, 404, {"error": "no such group of yours"})
            return
        vals = (name, json.dumps(uris), int(bool(req.get("shared"))), time.time())
        with app.pool.connection() as conn, conn.transaction():
            if gid is None:
                if conn.execute("SELECT COUNT(*) FROM site_groups WHERE owner = ?", (me,)).fetchone()[0] >= MOST:
                    raise ValueError(f"at most {MOST} groups each")
                gid = conn.execute("INSERT INTO site_groups (name, sites, shared, updated_at, owner) VALUES (?,?,?,?,?)",
                                   (*vals, me)).lastrowid
            else:
                conn.execute("UPDATE site_groups SET name = ?, sites = ?, shared = ?, updated_at = ? WHERE id = ?", (*vals, gid))
        send_json(h, 200, next(g for g in listing(app, claims, sc) if g["id"] == gid))

    @app.route("DELETE", "/site-groups/", "/site-groups/{n}")
    def delete_group(h, app, path, query, body):
        claims = require(h, app)
        if not claims:
            return
        gid = int(path.strip("/").split("/")[1])
        if not changeable(claims, access.scope(app, claims), gid):
            send_json(h, 404, {"error": "no such group of yours"})
            return
        with app.pool.connection() as conn:
            conn.execute("DELETE FROM site_groups WHERE id = ?", (gid,))
        send_json(h, 200, {"deleted": gid})
