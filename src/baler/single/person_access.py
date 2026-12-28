"""Everything one person still holds, and ending all of it at once (#555), for when someone leaves.

    GET  /auth/users/<id>/access       admin: their API keys, open sessions, repair links and last sign-in
    POST /auth/users/<id>/end-access   admin: disable the account, end its sessions, revoke its keys and withdraw its
                                       links, all or nothing, as one row of the audit

Their repair links are the ones they sent and the ones sent to their address: either opens a finding without signing
in. Keys they made for someone else, or for nobody, are listed apart and left alone: other things may run on them.
"""

from __future__ import annotations

import json
import time

SESSION = ("started", "seen", "ip")
KEY = ("id", "name", "role", "created_at", "created_by", "expires_at", "state")
LINKS = """SELECT l.id, l.finding_id, f.number, f.title, l.name, l.email, l.created_at, l.expires_at, l.last_used_at,
    lower(coalesce(l.email, '')) = :email AS theirs
FROM finding_links l JOIN findings f ON f.id = l.finding_id
WHERE l.revoked_at IS NULL AND l.expires_at > :now AND (lower(coalesce(l.email, '')) = :email
    OR l.issued_by = :email OR l.issued_by IN (SELECT value FROM json_each(:keys))
    OR EXISTS (SELECT 1 FROM finding_events e WHERE e.finding_id = l.finding_id AND e.action = 'sent'
               AND json_extract(e.detail, '$.link') = l.id AND lower(json_extract(e.detail, '$.sender_email')) = :email))
ORDER BY l.expires_at"""


def held(app, user: dict) -> dict:
    """What `user` holds that works, or would again if the account were enabled. No key, token or session id."""
    acc, email = app.accounts, user["email"]
    keys = [k for k in acc.list_api_keys() if k["revoked_at"] is None and k["state"] != "expired"]
    own = [k for k in keys if k["user_id"] == user["id"]]
    labels = [acc.api_key_label(k["id"]) for k in acc.list_api_keys() if k["user_id"] == user["id"]]  # revoked ones sent links too
    with app.pool.connection() as conn:
        links = conn.execute(LINKS, {"email": email, "now": time.time(), "keys": json.dumps(labels)}).fetchall()
        last = conn.execute("SELECT ts, ip FROM auth_audit WHERE event = 'signed in' AND lower(trim(who)) = ? "
                            "ORDER BY id DESC LIMIT 1", (email,)).fetchone()
    return {"last_sign_in": {"ts": last[0], "ip": last[1]} if last else None,
            "sessions": [{k: s[k] for k in SESSION} for s in acc.sessions() if s["email"] == email],
            "keys": [{k: x[k] for k in KEY} for x in own],
            "keys_made_for_others": [{**{k: x[k] for k in KEY}, "user": x["user"]} for x in keys
                                     if x["created_by"] == email and x["user_id"] != user["id"]],
            "links": [{"id": r[0], "finding_id": r[1], "finding": f"F-{r[2]}", "title": r[3], "to": r[4], "email": r[5],
                       "created_at": r[6], "expires_at": r[7], "last_used_at": r[8], "sent_to_them": bool(r[9])} for r in links]}


def end(app, user_id: str, claims: dict, ip: str | None) -> dict | None:
    """End all of it. LastAdmin when they are the last enabled admin, or the last who may save code; None for no such
    user. Everything, the audit row included, is one transaction: the pool gives a nested connection() the same one."""
    from baler.single import findings, findings_handoff
    from baler.single.app import _actor

    acc = app.accounts
    with app.pool.connection() as conn, conn.transaction():
        user = acc.get_user(user_id)
        if user is None:
            return None
        if user["role"] == "device":
            raise ValueError("a device account has no sessions or keys: disable or delete it on the Users page")
        acc._last_admin_check(conn, user, user["role"], True, code=False)
        had, now = held(app, user), time.time()
        conn.execute("UPDATE users SET disabled = 1, tokens_after = ? WHERE id = ?", (acc._stamp(), user_id))
        conn.execute("UPDATE api_keys SET revoked_at = ? WHERE user_id = ? AND revoked_at IS NULL", (now, user_id))
        actor = findings.actor_of(app, claims)
        for x in had["links"]:
            findings_handoff.revoke(app, x["finding_id"], x["id"], actor, now)
        done = {"sessions": len(had["sessions"]), "api_keys": [k["name"] for k in had["keys"]],
                "repair_links": [f"{x['finding']} to {x['to']}" for x in had["links"]]}
        acc.record(_actor(app, claims), ip, "all access ended", user["email"], {"disabled": user["disabled"], **done},
                   {"disabled": True, "sessions": 0, "api_keys": [], "repair_links": []})
    return done


def register(app) -> None:
    from baler.single.accounts import LastAdmin, client_ip
    from baler.single.app import _public, require, send_json

    @app.route("GET", "/auth/users/", "/auth/users/{id}/access")
    def read(h, app, path, query, body):
        if not require(h, app, "admin"):
            return
        user = app.accounts.get_user(path.rstrip("/").split("/")[-2])
        if user is None:
            send_json(h, 404, {"error": "no such user"})
            return
        send_json(h, 200, {"user": _public(user), **held(app, user)})

    @app.route("POST", "/auth/users/", "/auth/users/{id}/end-access")
    def end_all(h, app, path, query, body):
        claims = require(h, app, "admin")
        if not claims:
            return
        try:
            done = end(app, path.rstrip("/").split("/")[-2], claims, client_ip(h))
        except LastAdmin as exc:
            send_json(h, 409, {"error": str(exc)})
            return
        if done is None:
            send_json(h, 404, {"error": "no such user"})
            return
        send_json(h, 200, done)
