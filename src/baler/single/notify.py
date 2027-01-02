"""
Alarm notifications for single-node Baler: webhooks and email, with
escalation. SkySpark sends notifications from tasks that users subscribe to
(notifyExt) and has no escalation chain; here a notification target is one
row, and escalation is a target with a delay.

    target: {name, kind: webhook|email, target: URL or comma-separated addresses,
             min_severity: info|warning|critical, delay_min: 0, on_clear: true, enabled}

- `delay_min` 0: sent when an alarm opens (and, with on_clear, when it clears).
- `delay_min` N > 0: an **escalation**. It is sent only if the alarm is still open and
  not acknowledged N minutes after it opened. Chain several: the on-call engineer at
  0, the supervisor at 30, the manager at 120.

A dispatcher thread looks for alarm changes every few seconds and delivers
what's owed, oldest first, so a rule run never waits on a slow mail server
or a dead URL. Every delivery is logged (GET /notify/log), at most once per
alarm, target and event. Owed notifications survive a restart. A target
only hears about alarms opened after it was created.

Webhooks are HMAC-signed (X-Baler-Signature: sha256=..., key = the
target's secret) and retried 3 times (baler.webhooks). Private and
loopback addresses are allowed, since single-node runs on site; set
BALER_WEBHOOK_PUBLIC_ONLY=1 to refuse them. Email uses BALER_SMTP_HOST,
BALER_SMTP_FROM, etc. (baler.mailer).

    GET  /notify/targets          POST /notify/targets {...[, id]}   (admin)
    DELETE /notify/targets/<id>   POST /notify/targets/<id>/test     (admin)
    GET  /notify/log
"""

from __future__ import annotations

import os
import secrets
import threading
import time
import uuid
from urllib.parse import urlsplit

from baler.single import write_guard

KINDS = ("webhook", "email")
_RANK = {"info": 0, "warning": 1, "critical": 2}
_COLS = ("id", "name", "kind", "target", "secret", "min_severity", "delay_min", "on_clear", "enabled",
         "created_at", "last_at", "last_ok", "last_error")
BATCH = 200


def mask_url(url: str) -> str:
    """A webhook URL as it's shown back: the scheme and host, and the last 4 characters of the rest.
    The path or query is often the secret itself (a Slack or Teams incoming webhook, ?token=), and
    user:password@ is dropped. Enough to tell two targets apart."""
    u = urlsplit(url)
    if not u.scheme or not u.hostname:
        return url
    host = u.hostname + (f":{u.port}" if u.port else "")
    rest = u.path + (f"?{u.query}" if u.query else "")
    return f"{u.scheme}://{host}/" + (f"…{rest[-4:]}" if rest.strip("/") else "")


def scrub(text: str | None, url: str | None) -> str | None:
    """`text` (a delivery error) without the URL's secret parts: an HTTP library's error quotes them."""
    if not text or not url:
        return text
    u = urlsplit(url)
    rest = u.path + (f"?{u.query}" if u.query else "")
    for part, by in sorted([(url, mask_url(url)), (rest if rest.strip("/") else "", "…" + rest[-4:]),
                            (u.query, "…"), (u.password or "", "…")], key=lambda x: -len(x[0])):
        if len(part) >= 4:
            text = text.replace(part, by)
    return text


def _masked(t: dict) -> dict:
    if t["kind"] == "webhook":
        t["last_error"] = scrub(t.get("last_error"), t["target"])
        t["target"] = mask_url(t["target"])
    t["secret"] = "set" if t["secret"] else None
    return t


def targets(app, with_secret: bool = False) -> list[dict]:
    with app.pool.connection() as conn:
        rows = conn.execute(f"SELECT {', '.join(_COLS)} FROM notify_targets ORDER BY delay_min, name").fetchall()
    out = []
    for r in rows:
        t = dict(zip(_COLS, r))
        t["enabled"], t["on_clear"] = bool(t["enabled"]), bool(t["on_clear"])
        t["last_ok"] = None if t["last_ok"] is None else bool(t["last_ok"])
        out.append(t if with_secret else _masked(t))
    return out


def save(app, req: dict) -> dict:
    kind = req.get("kind")
    name, target = str(req.get("name", "")).strip(), str(req.get("target", "")).strip()
    sev = req.get("min_severity", "warning")
    try:
        delay = int(req.get("delay_min") or 0)
    except (TypeError, ValueError):
        raise ValueError("delay_min is whole minutes") from None
    if kind not in KINDS or not name or not target or sev not in _RANK or delay < 0:
        raise ValueError(f"a target needs name, kind ({', '.join(KINDS)}), target, "
                         f"min_severity ({', '.join(_RANK)}) and delay_min >= 0")
    if kind == "webhook" and not target.startswith(("http://", "https://")):
        raise ValueError("a webhook target is an http(s) URL")
    if kind == "email" and any("@" not in a or "\n" in a for a in _addresses(target)):
        raise ValueError("an email target is one or more addresses, comma-separated")
    tid = str(req.get("id") or uuid.uuid4())
    with app.pool.connection() as conn, conn.transaction():
        old = conn.execute("SELECT secret, target, kind FROM notify_targets WHERE id = ?", (tid,)).fetchone()
        if old and old[2] == "webhook" and target == mask_url(old[1]):
            target = old[1]  # an edit that sends back the masked URL keeps the real one
        secret = old[0] if old else (secrets.token_urlsafe(24) if kind == "webhook" else None)
        conn.execute("INSERT INTO notify_targets (id, name, kind, target, secret, min_severity, delay_min, on_clear, "
                     "enabled, created_at) VALUES (?,?,?,?,?,?,?,?,?,?) ON CONFLICT (id) DO UPDATE SET "
                     "name=excluded.name, kind=excluded.kind, target=excluded.target, "
                     "min_severity=excluded.min_severity, delay_min=excluded.delay_min, on_clear=excluded.on_clear, "
                     "enabled=excluded.enabled",
                     (tid, name, kind, target, secret, sev, delay, 1 if req.get("on_clear", True) else 0,
                      1 if req.get("enabled", True) else 0, time.time()))
    t = next(x for x in targets(app, with_secret=True) if x["id"] == tid)
    if old:  # the secret, and the URL, are shown once: when the target is made
        _masked(t)
    return t


def _addresses(text: str) -> list[str]:
    return [a.strip() for a in text.split(",") if a.strip()]


def _payload(event: str, alarm: dict, target: dict) -> dict:
    event = event.split(":")[0]  # still-open:<mute id>: the log's key, not the event's name
    return {"event": event, "target": target["name"],
            "alarm": {k: alarm.get(k) for k in ("id", "rule_name", "source", "point_ref", "point_dis", "message",
                                                "severity", "opened_at", "cleared_at", "acked_at", "acked_by",
                                                "start", "start_known")}}


def _subject_body(event: str, alarm: dict) -> tuple[str, str]:
    event = event.split(":")[0]
    verb = {"open": "Alarm", "clear": "Cleared", "escalate": "Not acknowledged", "test": "Test",
            "still-open": "Still open after its mute ended"}[event]
    subject = f"[Baler] {verb} ({alarm.get('severity')}): {alarm.get('message')} - {alarm.get('point_dis')}"
    subject = " ".join(subject.split())[:200]
    lines = [f"{verb}: {alarm.get('message')}",
             f"Point: {alarm.get('point_dis')} ({alarm.get('point_ref')})",
             f"Rule: {alarm.get('rule_name')}", f"Severity: {alarm.get('severity')}",
             f"Opened: {_when(alarm.get('opened_at'))}"]
    if alarm.get("start_words"):  # #475: when the fault began (or only when it was found), as every page says
        # it, in its site's zone, named (each time line names its own zone)
        lines.append(f"{alarm['start_words'][0].upper()}{alarm['start_words'][1:]}")
    if alarm.get("cleared_at"):
        lines.append(f"Cleared: {_when(alarm['cleared_at'])}")
    if event == "escalate":
        lines.append("Nobody has acknowledged it yet.")
    return subject, "\n".join(lines) + "\n"


def _when(ts) -> str:
    return time.strftime("%Y-%m-%d %H:%M:%S UTC", time.gmtime(ts)) if ts else ""


def deliver(target: dict, event: str, alarm: dict) -> tuple[bool, str | None]:
    if target["kind"] == "webhook":
        from baler import webhooks

        allow_private = os.environ.get("BALER_WEBHOOK_PUBLIC_ONLY", "0") != "1"
        return webhooks.deliver(target["target"], target["secret"] or "", _payload(event, alarm, target),
                                allow_private=allow_private)
    from baler import mailer

    subject, body = _subject_body(event, alarm)
    try:
        mailer.send(_addresses(target["target"]), subject, body)
        return True, None
    except mailer.MailError as exc:
        return False, str(exc)


def owed(app, now: float | None = None) -> list[tuple[dict, str, dict]]:
    """(target, event, alarm) for every notification due and not yet sent, oldest first."""
    from baler.single import alarms as al
    from baler.single import fault_validity

    now = now or time.time()
    ts = [t for t in targets(app, with_secret=True) if t["enabled"]]
    if not ts:
        return []
    oldest = min(t["created_at"] for t in ts)
    # a period judged on stale data (fault_validity) is not a building fault (the asymmetry rule): never notified.
    # After a split its valid part is a building fault from its first valid evaluation: a new open, from then. One
    # not judged yet (inputs_valid NULL) is not notifiable either, until it is stamped: every writer stamps at
    # insert, and fault_validity.stamp_pending covers any that didn't
    # An alarm about the system itself (#416: a connector, a gateway, a device, a process, the server: its target is
    # neither a point nor equipment, fault_validity.system_targets) has no readings to be valid or stale on: it
    # always notifies, once when it opens and once when it clears (the log's key), however often its message
    # changes. From when this started (meta system_alarms_notify_from, db.Pool): one that cleared before is
    # history, never sent on upgrade; one still open then is sent once
    from baler import haystack_api as ha

    every = [a for a in al.list_alarms(app, "all") if a["opened_at"] >= oldest]
    with app.pool.connection() as conn:
        system = fault_validity.system_targets(app, conn, [ha.ref_to_uri(a["point_ref"]) for a in every
                                                           if a["inputs_valid"] != 1])
        since = float((conn.execute("SELECT v FROM meta WHERE k = 'system_alarms_notify_from'").fetchone()
                       or ["0"])[0])
    every = [a for a in every if a["inputs_valid"] == 1 or (
        ha.ref_to_uri(a["point_ref"]) in system and (a["cleared_at"] is None or a["cleared_at"] >= since))]
    if not every:
        return []
    with app.pool.connection() as conn:
        sent = {(r[0], r[1], r[2]) for r in conn.execute(
            "SELECT alarm_id, target_id, event FROM notify_log WHERE alarm_id >= ?",
            (min(a["id"] for a in every),)).fetchall()}
    from baler.single import mutes

    muted = mutes.active(app, now)  # not notified while muted; once a mute ends, a fault still open is sent again
    unmuted: dict[int, list[int]] = {}
    for m in mutes.ended(app, now):
        unmuted.setdefault(m["period"], []).append(m["id"])
    out = []
    for t in ts:
        floor = _RANK[t["min_severity"]]
        for a in every:
            if a["opened_at"] < t["created_at"] or _RANK.get(a["severity"], 1) < floor:
                continue
            if a["id"] in muted and a["cleared_at"] is None:
                continue
            if t["delay_min"] == 0 and (a["id"], t["id"], "open") in sent:
                ended = unmuted.get(a["id"])  # only its latest mute's end: two that ended before a dispatch are one
                if ended and (a["id"], t["id"], f"still-open:{max(ended)}") not in sent:
                    out.append((t, f"still-open:{max(ended)}", a))
                    continue
            if t["delay_min"] > 0:
                due = (a["cleared_at"] is None and a["acked_at"] is None
                       and now - a["opened_at"] >= t["delay_min"] * 60)
                if due and (a["id"], t["id"], "escalate") not in sent:
                    out.append((t, "escalate", a))
                continue
            if (a["id"], t["id"], "open") not in sent:
                out.append((t, "open", a))
            elif t["on_clear"] and a["cleared_at"] is not None and (a["id"], t["id"], "clear") not in sent \
                    and not (a["cleared_why"] or "").startswith(fault_validity.SPLIT) \
                    and a["cleared_why"] != al.CLINICAL_CLEAR:  # #408: withheld on its unit, not put right
                out.append((t, "clear", a))
    out.sort(key=lambda x: (x[2]["cleared_at"] if x[1] == "clear" else x[2]["opened_at"]))
    return out[:BATCH]


def dispatch(app, now: float | None = None) -> int:
    """Deliver what's owed; returns how many were attempted."""
    from baler.single import mutes

    mutes.sweep(app, now)  # mutes past their end: recorded as ended, in the write audit
    n = 0
    for target, event, alarm in owed(app, now):
        ok, err = deliver(target, event, alarm)
        at = time.time()
        with app.pool.connection() as conn, conn.transaction():
            conn.execute("INSERT OR IGNORE INTO notify_log (alarm_id, target_id, event, at, ok, error) "
                         "VALUES (?,?,?,?,?,?)", (alarm["id"], target["id"], event, at, int(ok), err))
            conn.execute("UPDATE notify_targets SET last_at = ?, last_ok = ?, last_error = ? WHERE id = ?",
                         (at, int(ok), err, target["id"]))
        if not ok:
            print(f"notify {target['name']!r} ({event}, alarm {alarm['id']}) failed: {err}", flush=True)
        n += 1
    return n


def log(app, limit: int = 200) -> list[dict]:
    with app.pool.connection() as conn:
        rows = conn.execute("SELECT l.alarm_id, l.target_id, t.name, l.event, l.at, l.ok, l.error, t.target "
                            "FROM notify_log l "
                            "LEFT JOIN notify_targets t ON t.id = l.target_id ORDER BY l.at DESC LIMIT ?",
                            (limit,)).fetchall()
    return [{"alarm_id": r[0], "target_id": r[1], "target": r[2], "event": r[3], "at": r[4], "ok": bool(r[5]),
             "error": scrub(r[6], r[7])} for r in rows]


def start(app, every: float = 5.0) -> None:
    def loop():
        while not app._stop.wait(every):
            try:
                dispatch(app)
            except Exception as exc:  # noqa: BLE001 - keep the loop alive
                print(f"notify: {exc}", flush=True)
    threading.Thread(target=write_guard.machine_target("engine", loop), name="notify", daemon=True).start()


def register(app) -> None:
    from baler.single.app import json_body, require, send_json

    @app.route("GET", "/notify/targets")
    def get_targets(h, app, path, query, body):
        if require(h, app, "admin"):
            send_json(h, 200, targets(app))

    @app.route("POST", "/notify/targets")
    def save_target(h, app, path, query, body):
        if not require(h, app, "admin"):
            return
        try:
            send_json(h, 200, save(app, json_body(h)))
        except ValueError as exc:
            send_json(h, 400, {"error": str(exc)})

    @app.route("POST", "/notify/targets/", "/notify/targets/{id}/test")
    def test_target(h, app, path, query, body):
        if not require(h, app, "admin"):
            return
        parts = path.strip("/").split("/")
        t = next((x for x in targets(app, with_secret=True) if len(parts) == 4 and x["id"] == parts[2]), None)
        if t is None or parts[3] != "test":
            send_json(h, 404, {"error": "POST /notify/targets/<id>/test"})
            return
        sample = {"id": 0, "rule_name": "Test", "source": "test", "point_ref": None, "point_dis": "(test)",
                  "message": "a test notification from Baler", "severity": t["min_severity"],
                  "opened_at": time.time(), "cleared_at": None, "acked_at": None, "acked_by": None}
        ok, err = deliver(t, "test", sample)
        with app.pool.connection() as conn:
            conn.execute("UPDATE notify_targets SET last_at = ?, last_ok = ?, last_error = ? WHERE id = ?",
                         (time.time(), int(ok), err, t["id"]))
        send_json(h, 200, {"ok": ok, "error": scrub(err, t["target"]) if t["kind"] == "webhook" else err})

    @app.route("DELETE", "/notify/targets/", "/notify/targets/{id}")
    def del_target(h, app, path, query, body):
        if not require(h, app, "admin"):
            return
        tid = path.strip("/").split("/")[2]
        with app.pool.connection() as conn, conn.transaction():
            n = conn.execute("DELETE FROM notify_targets WHERE id = ?", (tid,)).rowcount
        send_json(h, 200 if n else 404, {"deleted": n} if n else {"deleted": 0, "error": "no such notification target"})

    @app.route("GET", "/notify/log")
    def get_log(h, app, path, query, body):
        if require(h, app, "admin"):
            send_json(h, 200, log(app))
