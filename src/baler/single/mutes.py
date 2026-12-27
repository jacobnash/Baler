"""Mute a fault period (calculations design A, "Mute"): it works like an override.

- An operator mutes one period (an alarm row: a rule's or a periods calc's) with a reason and an end time, at most
  MAX_DAYS ahead. Muting it again while muted renews it, with the new reason.
- While muted it isn't notified (notify.owed). At its end time it ends on its own: nothing has to run for that,
  a mute is in force only while `until` is ahead. The sweep (sweep(), from the notify dispatcher) records the end
  in the audit; the fault notifies again if it is still open.
- Every mute, renewal and end is a row in the write audit (write_audit, action mute, mute-renewed, mute-ended),
  beside the writes to the same point: who, when, the reason and the end time.

    POST /periods/<id>/mute {"reason": "...", "until": ISO time or epoch ms}    operator
"""

from __future__ import annotations

import json
import time

MAX_DAYS = 30


class MuteError(ValueError):
    def __init__(self, msg: str, status: int = 400):
        super().__init__(msg)
        self.status = status


def _audit(conn, who: str, action: str, alarm: tuple, until: float, reason: str | None, now: float,
           before: dict | None = None) -> None:
    """`before`, on a renewal: the mute it replaced (its until, reason and who)."""
    aid, uri, rule, message = alarm
    conn.execute("INSERT INTO write_audit (ts, who, action, target, value, before, expires_at, reason, ok, via) "
                 "VALUES (?, ?, ?, ?, ?, ?, ?, ?, 1, 'mute')",
                 (now, who, action, uri, json.dumps({"period": aid, "rule": rule, "message": message}),
                  json.dumps(before) if before else None, until, reason))


def mute(app, alarm_id: int, who: str, reason, until, now: float | None = None) -> dict:
    """Mute period `alarm_id` until `until` (epoch seconds), or renew its mute. MuteError says what is wrong."""
    now = now or time.time()
    if not isinstance(reason, str) or not reason.strip():
        raise MuteError("a mute needs a reason")
    reason = reason.strip()[:500]
    if not isinstance(until, (int, float)) or isinstance(until, bool):
        raise MuteError("until is when the mute ends: an ISO time or epoch ms")
    if until <= now:
        raise MuteError("that time has already passed: choose a later one")
    if until > now + MAX_DAYS * 86400 + 60:
        raise MuteError(f"a mute lasts {MAX_DAYS} days at most; renew it with a new reason when it ends")
    with app.pool.connection() as conn, conn.transaction():
        a = conn.execute("SELECT a.id, a.point_uri, coalesce(r.name, a.rule_id), a.message, a.cleared_at FROM alarms a "
                         "LEFT JOIN rules r ON r.id = a.rule_id WHERE a.id = ?", (alarm_id,)).fetchone()
        if a is None:
            raise MuteError("no such period", 404)
        if a[4] is not None:
            raise MuteError("this period has ended (the fault cleared): there is nothing to mute", 409)
        cur = conn.execute("SELECT id, until, reason, who FROM alarm_mutes WHERE alarm_id = ? AND until > ? AND ended_at IS NULL",
                           (alarm_id, now)).fetchone()
        if cur:
            conn.execute("UPDATE alarm_mutes SET until = ?, reason = ?, who = ?, at = ? WHERE id = ?",
                         (until, reason, who, now, cur[0]))
            mid, action = cur[0], "mute-renewed"
            before = {"until": cur[1], "reason": cur[2], "who": cur[3]}
        else:
            mid = conn.execute("INSERT INTO alarm_mutes (alarm_id, who, reason, at, until) VALUES (?, ?, ?, ?, ?) "
                               "RETURNING id", (alarm_id, who, reason, now, until)).fetchone()[0]
            action, before = "mute", None
        _audit(conn, who, action, a[:4], until, reason, now, before)
    return {"id": mid, "period": alarm_id, "who": who, "reason": reason, "at": now, "until": until, "renewed": action != "mute"}


def active(app, now: float | None = None) -> dict[int, dict]:
    """{alarm id: its mute} for every mute in force now."""
    now = now or time.time()
    with app.pool.connection() as conn:
        rows = conn.execute("SELECT id, alarm_id, who, reason, at, until FROM alarm_mutes WHERE until > ? "
                            "AND ended_at IS NULL", (now,)).fetchall()
    return {r[1]: {"id": r[0], "who": r[2], "reason": r[3], "at": r[4], "until": r[5]} for r in rows}


def ended(app, now: float | None = None) -> list[dict]:
    """Mutes that ended on their own, of periods still open: each notifies again once (notify.owed)."""
    now = now or time.time()
    with app.pool.connection() as conn:
        rows = conn.execute("SELECT m.id, m.alarm_id, m.until FROM alarm_mutes m JOIN alarms a ON a.id = m.alarm_id "
                            "WHERE m.until <= ? AND a.cleared_at IS NULL", (now,)).fetchall()
    return [{"id": r[0], "period": r[1], "until": r[2]} for r in rows]


def sweep(app, now: float | None = None) -> int:
    """Mutes past their end: marked ended and audited (who: "the clock"). Returns how many."""
    now = now or time.time()
    with app.pool.connection() as conn, conn.transaction():
        rows = conn.execute("SELECT m.id, m.until, a.id, a.point_uri, coalesce(r.name, a.rule_id), a.message "
                            "FROM alarm_mutes m JOIN alarms a ON a.id = m.alarm_id LEFT JOIN rules r ON r.id = a.rule_id "
                            "WHERE m.until <= ? AND m.ended_at IS NULL", (now,)).fetchall()
        for mid, until, *alarm in rows:
            conn.execute("UPDATE alarm_mutes SET ended_at = ?, ended_by = 'the clock' WHERE id = ?", (until, mid))
            _audit(conn, "the clock", "mute-ended", tuple(alarm), until, "its end time came", now)
    return len(rows)


def register(app) -> None:
    from baler.single.app import json_body, require, send_json
    from baler.single.calcs import _when

    @app.route("POST", "/periods/", "/periods/{n}/mute")
    def post_mute(h, app, path, query, body):
        claims = require(h, app, "operator")
        if not claims:
            return
        req = json_body(h)
        if not isinstance(req, dict):
            send_json(h, 400, {"error": 'send {"reason": "...", "until": "<ISO time>"}'})
            return
        from baler.single import access

        sc = access.scope(app, claims)
        if access.limited(sc):
            with app.pool.connection() as conn:
                row = conn.execute("SELECT point_uri FROM alarms WHERE id = ?",
                                   (int(path.strip("/").split("/")[1]),)).fetchone()
            if row is None or not sc.allows(row[0]):
                send_json(h, 404, {"error": "no such period"})
                return
        from baler.single.edit import _who as who_is  # a key by its name, never its id
        who = who_is(app, claims) or claims["sub"]
        ms = _when(req.get("until")) if isinstance(req.get("until"), (str, int)) and not isinstance(req.get("until"), bool) else None
        try:
            send_json(h, 200, mute(app, int(path.strip("/").split("/")[1]), who, req.get("reason"),
                                   None if ms is None else ms / 1000))
        except MuteError as exc:
            send_json(h, exc.status, {"error": str(exc)})
