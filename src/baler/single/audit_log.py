"""One page over every history of who did what (#551): filtered by date, person and kind, downloaded as CSV, and
forwarded to a log server.

    GET  /audit?kind=&who=&from=&to=&limit=   admin: the newest entries of all the histories below, or of one kind
    GET  /audit.csv?kind=&who=&from=&to=      admin: the same as CSV, up to CSV_MAX entries
    GET  /audit/forwarding                    admin: where entries are sent, and how the last sending went
    POST /audit/forwarding/test               admin: send one test message now

Each history stays in the table its module writes; they are only read here. Forwarding (the setting `syslog`) reads
them too: tick() sends what is new since the last id sent of each (meta 'syslog_sent'), so an entry is sent whoever
wrote it, and one written while the log server was away is sent later. RFC 5424 messages, one JSON object each; over
TCP with the octet count of RFC 6587. No hash, token or key is in any of these tables (accounts._UNAUDITED).
"""

from __future__ import annotations

import csv
import datetime as dt
import io
import json
import re
import socket
import threading
import time
from zoneinfo import ZoneInfo

CSV_MAX = 50_000
EVERY_S = 5.0
BATCH = 500
PRI = 13 * 8 + 5  # facility "log audit", severity "notice"
END = 1 << 62
# kind -> (what a person calls it, its rows as: id, ts, who, ip, event, about, before, after, note).
# :start and :end in epoch seconds, :above and :upto ids, :who a person in lower case or empty
TAIL = " AND ts >= :start AND ts < :end AND id > :above AND id <= :upto ORDER BY id DESC LIMIT :limit"
WRITES = ("SELECT id, ts, who, ip, action, target || coalesce(' level ' || level, ''), NULL, value, coalesce(reason, '') || "
          "CASE WHEN ok THEN '' ELSE ' (failed: ' || coalesce(error, '') || ')' END FROM write_audit "
          "WHERE instr(lower(coalesce(who, '')), :who) > 0")
HISTORIES = {
    "sign-ins": ("Sign-ins and refusals",
                 "SELECT id, ts, who, ip, event, NULL, NULL, NULL, detail FROM auth_audit "
                 "WHERE instr(lower(coalesce(who, '')), :who) > 0" + TAIL),
    "accounts": ("Users, API keys and readings changed",
                 "SELECT id, ts, actor, ip, event, target, before, after, NULL FROM access_audit "
                 "WHERE instr(lower(coalesce(actor, '') || ' ' || coalesce(target, '')), :who) > 0" + TAIL),
    "settings": ("Settings",
                 "SELECT id, ts, who, NULL, 'setting changed', k, before, after, reason FROM settings_audit "
                 "WHERE instr(lower(coalesce(who, '')), :who) > 0" + TAIL),
    "records": ("Sites, equipment and points",
                # a detail is JSON, or plain words (a pack rule's code brought up to date)
                "SELECT id, ts, coalesce(json_extract(CASE WHEN json_valid(detail) THEN detail END, '$.by'), user_sub), NULL, "
                "action, entity_uri, NULL, detail, NULL FROM record_edits WHERE instr(lower(coalesce(json_extract("
                "CASE WHEN json_valid(detail) THEN detail END, '$.by'), user_sub, '')), :who) > 0" + TAIL),
    "commands": ("Commands to equipment", WRITES + " AND via IS NOT 'mute'" + TAIL),
    "mutes": ("Mutes", WRITES + " AND via = 'mute'" + TAIL),
    "connectors": ("Connectors",
                   "SELECT id, ts, who, NULL, action, target, NULL, NULL, CASE WHEN ok THEN '' ELSE 'failed: ' || "
                   "coalesce(error, '') END FROM connector_audit WHERE instr(lower(coalesce(who, '')), :who) > 0" + TAIL),
    "calculations": ("Calculations",
                     "SELECT id, ts, who, NULL, action, 'calculation ' || calc_id || coalesce(' version ' || version, ''), "
                     "NULL, NULL, reason FROM calc_audit WHERE instr(lower(coalesce(who, '')), :who) > 0" + TAIL),
}
NEWEST = {"sign-ins": "SELECT max(id) FROM auth_audit", "accounts": "SELECT max(id) FROM access_audit",
          "settings": "SELECT max(id) FROM settings_audit", "records": "SELECT max(id) FROM record_edits",
          "commands": "SELECT max(id) FROM write_audit", "mutes": "SELECT max(id) FROM write_audit",
          "connectors": "SELECT max(id) FROM connector_audit", "calculations": "SELECT max(id) FROM calc_audit"}
_NOISE = frozenset({"id", "org_id", "created_at", "created_by", "email", "user_id", "by"})
_CONTROL = re.compile(r"[\x00-\x1f\x7f]+")


def zone(app) -> str:
    """The zone the pages show times in for an admin (app._reach)."""
    from baler.single import ranges

    try:
        return ranges.zone_of(app, [])
    except Exception:  # noqa: BLE001 - no graph to ask: the times still show
        return "UTC"


def when(ts, tz: str) -> str:
    return dt.datetime.fromtimestamp(ts, ZoneInfo(tz)).strftime("%Y-%m-%d %H:%M:%S %Z")


def _words(raw, tz: str) -> str:
    """A stored before or after in words: ids left out, and a time (a key's expiry) as a date, never a number."""
    from baler.single.fieldconn import _scrub

    if raw is None:
        return ""
    try:
        v = json.loads(raw)
    except ValueError:
        return _scrub(str(raw))[:1000]
    if not isinstance(v, dict):
        return _scrub(v if isinstance(v, str) else json.dumps(v))[:1000]
    out = []
    for k, x in v.items():
        if k in _NOISE:
            continue
        if k.endswith("_at") and isinstance(x, (int, float)) and not isinstance(x, bool):
            x = when(x, tz)
        elif x is None:
            x = "every site" if k == "sites" else "none"
        elif not isinstance(x, str):
            x = json.dumps(x)
        out.append(f"{k}: {x}")
    return _scrub("; ".join(out))[:1000]


def _read(conn, kind: str, tz: str, start=0.0, end=1e12, who="", limit=BATCH, above=0, upto=END) -> list[dict]:
    from baler.single.fieldconn import _scrub

    rows = conn.execute(HISTORIES[kind][1], {"start": start, "end": end, "above": above, "upto": upto,
                                               "who": who.strip().lower(), "limit": limit}).fetchall()
    return [{"id": r[0], "ts": r[1], "kind": kind, "who": r[2], "ip": r[3], "event": r[4],
             "about": (r[5] or "").removeprefix("urn:point:"), "before": _words(r[6], tz), "after": _words(r[7], tz),
             "note": _scrub(r[8] or "")} for r in rows]


def entries(app, kind: str | None = None, who: str = "", start: float = 0.0, end: float = 1e12, limit: int = 200) -> list[dict]:
    """The newest `limit` entries of one history, or of all of them together, newest first."""
    from baler.single import site_settings

    tz, out = zone(app), []
    with app.pool.connection() as conn:
        site_settings.ensure(conn)
        for k in [kind] if kind else HISTORIES:
            out += _read(conn, k, tz, start, end, who, limit)
    return sorted(out, key=lambda r: -r["ts"])[:limit]


def _asked(app, query: dict) -> dict:
    """The filter of a request: ValueError in plain words for a kind or date that isn't one. `to` is included."""
    def arg(k):
        return (query.get(k) or [""])[0].strip()

    def day(k, plus=0):
        try:
            d = dt.date.fromisoformat(arg(k)) + dt.timedelta(days=plus)
            return dt.datetime.combine(d, dt.time(), ZoneInfo(zone(app))).timestamp()
        except (ValueError, OverflowError):
            raise ValueError(f"{k} is a date, like 2026-01-31") from None

    if arg("kind") and arg("kind") not in HISTORIES:
        raise ValueError(f"kind is one of {', '.join(HISTORIES)}")
    return {"kind": arg("kind") or None, "who": arg("who"), **({"start": day("from")} if arg("from") else {}),
            **({"end": day("to", 1)} if arg("to") else {})}


def send_csv(h, name: str, rows) -> None:
    """A CSV download. A cell a spreadsheet would run as a formula starts with ' instead: names in the audit are
    whatever a stranger typed at the sign-in form."""
    out = io.StringIO()
    w = csv.writer(out)
    for r in rows:
        w.writerow(["'" + c if c[:1] in ("=", "+", "-", "@", "\t", "\r") else c for c in ("" if c is None else str(c) for c in r)])
    body = b"\xef\xbb\xbf" + out.getvalue().encode()  # the mark Excel needs to read it as UTF-8
    h.send_response(200)
    h._baler_sent = True
    h.send_header("Content-Type", "text/csv; charset=utf-8")
    h.send_header("Content-Disposition", f'attachment; filename="{name}"')
    h.send_header("Content-Length", str(len(body)))
    h.send_header("Cache-Control", "no-store")
    h.end_headers()
    h.wfile.write(body)


# ------------------------------------------------------------------ forwarding

def _message(entry: dict) -> bytes:
    at = dt.datetime.fromtimestamp(entry["ts"], dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%f")[:-3] + "Z"
    host = re.sub(r"[^\x21-\x7e]", "", socket.gethostname())[:255] or "-"
    # JSON in ASCII: a line break or control character someone typed can't start a message of its own
    said = json.dumps({k: _CONTROL.sub(" ", v)[:400] if isinstance(v, str) else v
                       for k, v in entry.items() if v not in (None, "") and k != "ts"})
    return ("<" + str(PRI) + f">1 {at} {host} baler - {entry['kind']} - {said}").encode("ascii")


def _send(cfg: dict, messages: list[bytes]) -> None:
    """OSError when it can't. Over UDP nothing says whether they arrived."""
    if cfg["protocol"] == "tcp":
        with socket.create_connection((cfg["host"], cfg["port"]), timeout=5) as s:
            for m in messages:
                s.sendall(str(len(m)).encode() + b" " + m)
        return
    family, kind, proto, _name, addr = socket.getaddrinfo(cfg["host"], cfg["port"], type=socket.SOCK_DGRAM)[0]
    with socket.socket(family, kind, proto) as s:
        for m in messages:
            s.sendto(m, addr)


def tick(app) -> int:
    """Send what is new. While forwarding is off, only remember where the histories are, so that turning it on sends
    from there and never the past."""
    from baler.single import site_settings

    cfg = site_settings.get(app, "syslog")
    with app.pool.connection() as conn:
        newest = {k: conn.execute(q).fetchone()[0] or 0 for k, q in NEWEST.items()}
        kept = conn.execute("SELECT v FROM meta WHERE k = 'syslog_sent'").fetchone()
        if not cfg["host"]:
            app.syslog_from = newest
            if kept:
                conn.execute("DELETE FROM meta WHERE k = 'syslog_sent'")
            return 0
    sent = {**(getattr(app, "syslog_from", None) or newest), **(json.loads(kept[0]) if kept else {})}
    tz, n = zone(app), 0
    for k, last in newest.items():
        while sent[k] < last:
            upto = min(sent[k] + BATCH, last)
            with app.pool.connection() as conn:
                rows = _read(conn, k, tz, above=sent[k], upto=upto)
            try:
                if rows:
                    _send(cfg, [_message(r) for r in reversed(rows)])
            except OSError as exc:  # kept: sent once the log server answers
                app.syslog_status = {**app.syslog_status, "error": str(exc), "error_at": time.time()}
                return n
            sent[k], n = upto, n + len(rows)
            with app.pool.connection() as conn:
                conn.execute("INSERT OR REPLACE INTO meta (k, v) VALUES ('syslog_sent', ?)", (json.dumps(sent),))
    app.syslog_status = {"sent_at": time.time() if n else app.syslog_status["sent_at"], "error": None, "error_at": None}
    if not n and not kept:
        with app.pool.connection() as conn:
            conn.execute("INSERT OR REPLACE INTO meta (k, v) VALUES ('syslog_sent', ?)", (json.dumps(sent),))
    return n


def start(app) -> None:
    def loop():
        while True:
            try:
                tick(app)
            except Exception as exc:  # noqa: BLE001 - keep the loop alive
                app.syslog_status = {**app.syslog_status, "error": str(exc), "error_at": time.time()}  # the page says so
                print(f"audit forwarding: {exc}", flush=True)
            if app._stop.wait(EVERY_S):
                return

    threading.Thread(target=loop, name="audit-forward", daemon=True).start()


def register(app) -> None:
    from baler.single import site_settings
    from baler.single.app import _limit, require, send_json

    app.syslog_status = {"sent_at": None, "error": None, "error_at": None}

    @app.route("GET", "/audit")
    def read(h, app, path, query, body):
        if require(h, app, "admin"):
            send_json(h, 200, {"kinds": {k: v[0] for k, v in HISTORIES.items()},
                               "rows": entries(app, **_asked(app, query), limit=_limit(query))})

    @app.route("GET", "/audit.csv")
    def download(h, app, path, query, body):
        if not require(h, app, "admin"):
            return
        tz, rows = zone(app), entries(app, **_asked(app, query), limit=CSV_MAX + 1)
        out = [["When", "When (UTC)", "Kind", "Who", "From", "What", "About", "Before", "After", "Note"]]
        out += [[when(r["ts"], tz), when(r["ts"], "UTC"), HISTORIES[r["kind"]][0], r["who"], r["ip"], r["event"], r["about"],
                 r["before"], r["after"], r["note"]] for r in rows[:CSV_MAX]]
        if len(rows) > CSV_MAX:
            out.append([f"Only the newest {CSV_MAX} entries are here: choose dates to get the earlier ones."])
        send_csv(h, "audit.csv", out)

    @app.route("GET", "/audit/forwarding")
    def forwarding(h, app, path, query, body):
        if require(h, app, "admin"):
            send_json(h, 200, {"syslog": site_settings.get(app, "syslog"), **app.syslog_status})

    @app.route("POST", "/audit/forwarding/test")
    def test(h, app, path, query, body):
        claims = require(h, app, "admin")
        if not claims:
            return
        from baler.single.app import _actor

        cfg = site_settings.get(app, "syslog")
        if not cfg["host"]:
            raise ValueError("no log server is set: save its address first")
        try:
            _send(cfg, [_message({"ts": time.time(), "kind": "test", "event": "test message", "who": _actor(app, claims)})])
        except OSError as exc:
            send_json(h, 502, {"error": f"could not send to {cfg['host']}: {exc}"})
            return
        send_json(h, 200, {"ok": True, "note": "Sent. UDP gives no answer: look for it on the log server."
                           if cfg["protocol"] == "udp" else "Sent: the log server took it."})
