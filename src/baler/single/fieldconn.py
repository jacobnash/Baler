"""Polled field connectors: SQL, OPC UA, SNMP and oBIX, one module each behind one small interface.

A connection is a row (like a Haystack source, baler.single.sources): a kind, a name, its settings,
its secrets, a schedule. Each run asks the kind's driver for what is new since the connection's
watermark and writes it as history, the watermark saved in the same transaction as the samples,
so a restart neither repeats nor skips anything the driver can give again. Reads only: no driver
writes to a device.

    GET    /connectors/sources              operator: connections, health, the kinds and their fields (no secrets)
    POST   /connectors/sources              admin: {id?, kind, name, settings, secrets?, schedule?, enabled?}
    POST   /connectors/sources/test         admin: the same body (or {id}): connect and read once, store nothing
    POST   /connectors/sources/<id>/poll    operator: poll now (the retry)
    POST   /connectors/sources/<id>/browse  admin: what the device offers ({at?}: a node, OID or href to start from)
    POST   /connectors/sources/<id>/pin     admin: {fingerprint} accept the server's own certificate (null: forget it)
    DELETE /connectors/sources/<id>         admin

Points are `urn:point:<kind>/<key>/<point>`: `key` is fixed when the connection is made (a rename keeps
its points), `point` is the mapped name. Every change and every refused attempt goes into the
connectors' audit (connector_audit, GET /connectors/audit), secrets left out. Secrets are kept in the
database file as the Haystack sources' passwords are, and never sent back: GET says only which are set.

The driver interface (one module per kind, registered in DRIVERS):

    kind, title                  "sql", "SQL database"
    fields                       [{name, label, type: text|number|lines|bool|secret, placeholder?, help?, default?}]
    target                       settings naming the server: a change drops stored secrets unless given again
    scope                        settings saying what is read: a change resets the watermark
    check(settings) -> settings  normalised; ValueError says what is wrong
    test(settings, secrets) -> {"ok": True, "detail": str, "sample": [...]}; raises on failure
    poll(settings, secrets, state) -> (readings, state)   readings: (point, value, epoch s UTC, unit|None);
                                 state["errors"] {point: why} is a warning, state["meta"] {point: tags} the
                                 point's identification fields (written as tags, not kept in the state)
    browse(settings, secrets, at) -> [dict]               optional
    pins_tls = True              optional: the kind connects over HTTPS through baler.single.tlspin, and an admin
                                 may accept a server's own certificate for one connection (settings["tls_pin"],
                                 set only through POST .../pin, kept while the target stays the same)
    recheck(settings, secrets, state, held) -> (readings, found)   optional: run once a day (RECHECK_EVERY_S)
                                 after a poll; held(point, start_ms, end_ms) gives the timestamps held here;
                                 found["summary"] is shown with the connection (late uploads read again)
"""

from __future__ import annotations

import json
import math
import re
import threading
import time
import uuid
from pathlib import Path

from baler import sparql_terms as sq
from baler.single import jobs as jobsmod
from baler.single import write_guard

SCHEMA = """CREATE TABLE IF NOT EXISTS field_connections (
    id TEXT PRIMARY KEY, kind TEXT NOT NULL, name TEXT NOT NULL UNIQUE, key TEXT NOT NULL,
    settings TEXT NOT NULL, secrets TEXT NOT NULL DEFAULT '{}', schedule TEXT NOT NULL, enabled INTEGER NOT NULL,
    changed_by TEXT, changed_at REAL, state TEXT NOT NULL DEFAULT '{}', next_run REAL,
    last_start REAL, last_ok REAL, last_error_at REAL, last_error TEXT, last_seconds REAL, last_rows INTEGER,
    newest_ts REAL, last_warning TEXT, UNIQUE (kind, key))"""
_COLS = ("id", "kind", "name", "key", "settings", "secrets", "schedule", "enabled", "changed_by", "changed_at",
         "state", "next_run", "last_start", "last_ok", "last_error_at", "last_error", "last_seconds", "last_rows",
         "newest_ts", "last_warning")
DRIVERS: dict = {}
RECHECK_EVERY_S = 86400
_POINT = re.compile(r"[^A-Za-z0-9_.-]+")


def driver(kind: str):
    if kind not in DRIVERS:
        raise ValueError(f"kind is one of {', '.join(sorted(DRIVERS))}")
    return DRIVERS[kind]


def point_name(text) -> str:
    """A mapped name as a point id segment: letters, digits, _ . - (anything else as _)."""
    out = _POINT.sub("_", str(text)).strip("_.")[:120]
    if not out:
        raise ValueError(f"{text!r} doesn't make a point name")
    return out


def no_password_in(url: str, secret: str = "password") -> str:
    """`url` with no password in it (user:pw@, or ?password=): those belong in the secret field, which is
    never shown, not in settings, which operators and the audit see."""
    import urllib.parse

    parts = urllib.parse.urlsplit(url)
    if parts.password is not None or re.search(r"(?i)(^|[?&;])(password|passwd|pwd)=", parts.query):
        raise ValueError(f"put the {secret} in its own field, not in the url (settings are shown to operators)")
    return url


def whole(value, name: str, lo: int, hi: int, default: int) -> int:
    """A whole-number setting from lo to hi; empty is the default. ValueError says what is wrong."""
    if value is None or value == "":
        return default
    try:
        f = float(value)
    except (TypeError, ValueError):
        f = None
    # not finite (inf, 1e999, nan) is refused like any other bad value: int() of it would raise OverflowError
    if isinstance(value, bool) or f is None or not math.isfinite(f) or f != int(f) or not lo <= f <= hi:
        raise ValueError(f"{name} is a whole number from {lo} to {hi}")
    return int(f)


def recheck_text(found: dict) -> str:
    """What a daily re-check did, in one line: "re-read 1 day after late upload (point 2026-12-21)"."""
    rr = found.get("reread") or []
    if rr:
        which = ", ".join(f"{r['point']} {r['day']}" for r in rr[:10]) + (f" and {len(rr) - 10} more" if len(rr) > 10 else "")
        text = f"re-read {len(rr)} day{'' if len(rr) == 1 else 's'} after late upload ({which})"
    elif not found.get("days"):
        text = "daily re-check off"
    else:
        text = f"re-check of the last {found['days']} days: no day had grown"
    if found.get("histories"):
        text += f"; {found.get('checked', 0)} of {found['histories']} histories checked, {found.get('requests', 0)} requests"
    return text


def point_uri(kind: str, key: str, point: str) -> str:
    return f"urn:point:{kind}/{key}/{point}"


def items(value, need_unit: bool = True) -> list[dict]:
    """The mapping, from a list of {address, point?, unit?} or lines `address | point | unit`."""
    if isinstance(value, str):
        value = [dict(zip(("address", "point", "unit"), (p.strip() for p in line.split("|"))))
                 for line in value.splitlines() if line.strip() and not line.strip().startswith("#")]
    if not isinstance(value, list) or not all(isinstance(i, dict) and str(i.get("address") or "").strip() for i in value):
        raise ValueError("items are lines `address | point name | unit` (point name and unit optional)")
    out = []
    for i in value:
        addr = str(i["address"]).strip()
        out.append({"address": addr, "point": point_name(i.get("point") or addr),
                    "label": str(i.get("point") or addr).strip(),  # as written, before it was made id-safe
                    "unit": (str(i.get("unit")).strip() or None) if i.get("unit") else None})
    names = [i["point"] for i in out]
    if len(set(names)) != len(names):
        raise ValueError("two items map to the same point name")
    return out


# ------------------------------------------------------------------ storage

def _row(r, with_secrets=False) -> dict:
    c = dict(zip(_COLS, r))
    c["settings"], c["state"] = json.loads(c["settings"]), json.loads(c["state"])
    sec = json.loads(c["secrets"])
    c["secrets"] = sec if with_secrets else {k: bool(v) for k, v in sec.items()}
    c["enabled"] = bool(c["enabled"])
    return c


def connections(app, with_secrets: bool = False) -> list[dict]:
    with app.pool.connection() as conn:
        rows = conn.execute(f"SELECT {', '.join(_COLS)} FROM field_connections ORDER BY name").fetchall()
    now = time.time()
    out = []
    for r in rows:
        c = _row(r, with_secrets)
        c["running"] = c["id"] in app.fieldconn_running
        c.update(health(c, now))
        rc = c["state"].get("recheck") or {}
        c["recheck"] = {"at": rc["at"], "summary": rc["summary"]} if rc.get("summary") else None
        if not with_secrets:
            c.pop("state")
        out.append(c)
    return out


def one(app, cid: str, with_secrets: bool = False) -> dict | None:
    return next((c for c in connections(app, with_secrets) if c["id"] == cid), None)


def health(c: dict, now: float) -> dict:
    """state: failing (the last poll failed), ok, or not run yet; lag_s: now less the newest sample held."""
    failing = c["last_error_at"] is not None and (c["last_ok"] is None or c["last_error_at"] > c["last_ok"])
    return {"health": "failing" if failing else "ok" if c["last_ok"] else "not run yet",
            "lag_s": None if c["newest_ts"] is None else round(max(0.0, now - c["newest_ts"]))}


def prepare(app, req: dict) -> tuple[dict, dict | None]:
    """The connection `req` describes, checked, with stored secrets filled in; and the stored row, if any."""
    old = one(app, str(req["id"]), with_secrets=True) if req.get("id") else None
    if req.get("id") and old is None:
        raise LookupError("no connection with that id")
    kind = str(req.get("kind") or (old or {}).get("kind") or "")
    drv = driver(kind)
    if old and old["kind"] != kind:
        raise ValueError("a connection's kind can't change: make a new one")
    settings = req.get("settings", (old or {}).get("settings"))
    if not isinstance(settings, dict):
        raise TypeError("settings is an object")
    secrets_in = req.get("secrets") or {}
    if not isinstance(secrets_in, dict):
        raise TypeError("secrets is an object")
    unknown = set(secrets_in) - set(drv.secrets)
    if unknown:
        raise ValueError(f"{kind} keeps no secret called {min(unknown)!r}")
    checked = drv.check(dict(settings))
    notes = []
    if settings.get("verify_tls") is False:
        notes.append("verify_tls is no longer a setting: certificates are always checked. For a station's own "
                     "certificate, accept its fingerprint (POST /connectors/sources/<id>/pin) after the first refusal")
    stored = dict((old or {}).get("secrets") or {})
    new_target = bool(old) and any(old["settings"].get(k) != checked.get(k) for k in drv.target)
    # an accepted certificate is set only through .../pin, and kept while the server stays the same
    checked.pop("tls_pin", None)
    pin = (old or {}).get("settings", {}).get("tls_pin")
    if pin and not new_target:
        checked["tls_pin"] = pin
    elif pin:
        notes.append("the certificate accepted for the old server was dropped: the new one is checked afresh")
    # a stored secret goes only to the server it was given for: a new target (url, host, port) needs it again
    if old and stored and new_target:
        given = {k for k, v in secrets_in.items() if v not in ("", None)}
        if set(stored) - given:
            notes.append(f"the stored {', '.join(sorted(set(stored) - given))} wasn't sent to the new "
                         f"{'/'.join(drv.target)}: enter it again for this server")
        stored = {}
    # a secret left out (or sent empty) keeps the stored one; null clears it
    secrets = {**stored, **{k: v for k, v in secrets_in.items() if v != ""}}
    secrets = {k: str(v) for k, v in secrets.items() if v is not None}
    state = dict((old or {}).get("state") or {})
    state.pop("no_history", None)  # a save is the way to ask again whether a node keeps history
    if old and any(old["settings"].get(k) != checked.get(k) for k in drv.scope):
        state = {}
        notes.append("the watermark was reset (what is read changed): the next poll starts over, and samples "
                     "already held are written again unchanged")
    name = str(req.get("name") or (old or {}).get("name") or "").strip()
    if not name or len(name) > 80:
        raise ValueError("a connection needs a name (at most 80 characters)")
    schedule = str(req.get("schedule") or (old or {}).get("schedule") or "every 1min")
    jobsmod.parse_schedule(schedule)
    out = {"id": (old or {}).get("id") or str(uuid.uuid4()), "kind": kind, "name": name,
           "key": (old or {}).get("key") or point_name(name.lower())[:40],
           "settings": checked, "secrets": secrets, "schedule": schedule,
           "enabled": bool(req.get("enabled", (old or {}).get("enabled", True))), "state": state, "notes": notes}
    return out, old


def save(app, c: dict, who: str) -> dict:
    with app.pool.connection() as conn, conn.transaction():
        clash = conn.execute("SELECT id FROM field_connections WHERE (name = ? OR (kind = ? AND key = ?)) AND id != ?",
                             (c["name"], c["kind"], c["key"], c["id"])).fetchone()
        if clash:
            raise ValueError("another connection has that name")
        conn.execute(
            "INSERT INTO field_connections (id, kind, name, key, settings, secrets, schedule, enabled, changed_by, "
            "changed_at, next_run, state) VALUES (?,?,?,?,?,?,?,?,?,?,?,?) ON CONFLICT (id) DO UPDATE SET "
            "name=excluded.name, settings=excluded.settings, secrets=excluded.secrets, schedule=excluded.schedule, "
            "enabled=excluded.enabled, changed_by=excluded.changed_by, changed_at=excluded.changed_at, "
            "next_run=excluded.next_run, state=excluded.state",
            (c["id"], c["kind"], c["name"], c["key"], json.dumps(c["settings"]), json.dumps(c["secrets"]),
             c["schedule"], int(c["enabled"]), who, time.time(), time.time(), json.dumps(c.get("state") or {})))
    out = one(app, c["id"])
    if c.get("notes"):
        out["notes"] = c["notes"]
    return out


def public(c: dict) -> dict:
    """What an audit row or a reply may show of a connection: no secret values."""
    return {k: ({s: bool(v) for s, v in c[k].items()} if k == "secrets" else c[k])
            for k in ("kind", "name", "settings", "secrets", "schedule", "enabled") if k in c}


# ------------------------------------------------------------------ polling

def write(app, c: dict, readings, state: dict) -> tuple[int, float | None]:
    """The readings as history and the new watermark, in one transaction: both or neither."""
    from rdflib import RDF, Literal, URIRef

    from baler import ingest
    from baler.single import history as hist
    from baler.store import TD

    rows, new = [], []
    for point, value, ts, unit in readings:
        uri = point_uri(c["kind"], c["key"], point_name(point))
        if URIRef(uri) not in ingest._known_points:
            new.append(URIRef(uri))
        if isinstance(value, float) and math.isnan(value):
            value = None
        rows.append((uri, value, round(ts * 1000), unit, point))
    if new:
        app.store.add_many([t for u in dict.fromkeys(new)
                            for t in ((u, RDF.type, TD.RawPoint), (u, TD.sourceTopic, Literal(str(u)[len("urn:point:"):])))])
    newest = max((r[2] / 1000 for r in rows), default=None)

    def then(conn):  # not over a save made while this poll ran (it may have reset the watermark)
        conn.execute("UPDATE field_connections SET state = ?, newest_ts = MAX(COALESCE(newest_ts, 0), COALESCE(?, 0)) "
                     "WHERE id = ? AND changed_at IS ?", (json.dumps(state), newest, c["id"], c.get("changed_at")))

    with app.pool.connection() as conn, hist.writer("machine", f"connection {c.get('name')}"):
        if rows:  # a restated reading is the connector's to send, and audited (history._audit_in)
            n = hist.write_point_values(conn, rows, then=then)
        else:
            with conn.transaction():
                then(conn)
            n = 0
    if new:  # after the samples are in: a slow or failing describe() costs them nothing
        try:
            identify(app, c, {str(u) for u in new}, readings)
            ingest._known_points.update(new)  # known only once written and identified: else the next poll tries again
        except Exception as exc:  # noqa: BLE001 - still unknown, so the next poll identifies them
            print(f"connection {c.get('name')!r}: identify: {type(exc).__name__}: {exc}"[:300], flush=True)
    return n, newest


IDENT_TAGS = ("navName", "srcPath", "srcDescription", "srcDevice", "srcUnit", "srcKind", "srcObject", "enum")


def _kind_of(value) -> str | None:
    if isinstance(value, bool):
        return "Bool"
    if isinstance(value, (int, float)):
        return "Number"
    if isinstance(value, str):
        return "Str"
    return None


@write_guard.as_machine("connector")  # what its server or device says (write_guard)
def identify(app, c: dict, uris: set[str], readings) -> dict[str, dict]:
    """A point's identification, written once, the first time it is seen (never over what is there: an
    operator's fix goes on unit / kind, these stay the source's own words): navName (the source's name for
    it), srcPath (its address: node id, href, OID, id), srcDevice (the connection), srcUnit and srcKind (as
    the source gave them), and what the driver's describe() adds (srcDescription, enum, a better navName
    and srcUnit). The tagging workbench reads these. A describe() that fails costs only its extras."""
    from rdflib import URIRef

    from baler import ingest
    from baler.store import HAYSTACK

    addr = {}
    try:
        for it in (c.get("settings") or {}).get("items") or []:
            addr[point_name(it["point"])] = it
    except (TypeError, KeyError, ValueError):
        addr = {}
    first: dict[str, tuple] = {}
    for point, value, _ts, unit in readings:
        uri = point_uri(c["kind"], c["key"], point_name(point))
        if uri in uris and uri not in first:
            first[uri] = (point, value, unit)
    out: dict[str, dict] = {}
    known = set()  # identified before: a restart forgets which points it has seen, not the graph
    if first:
        vals = sq.iris(first)
        known = {str(r.p) for r in app.store.query(f"SELECT ?p WHERE {{ VALUES ?p {{ {vals} }} "
                                                   f"?p {sq.iri(HAYSTACK.navName)} ?n }}")}
    for uri, (point, value, unit) in first.items():
        if uri in known:
            continue
        it = addr.get(point_name(point)) or {}
        tags = {"navName": str(it.get("label") or point), "srcPath": str(it.get("address") or point), "srcDevice": c.get("name")}
        if unit or it.get("unit"):
            tags["srcUnit"] = str(unit or it.get("unit"))
        if _kind_of(value):
            tags["srcKind"] = _kind_of(value)
        out[uri] = tags
    drv = DRIVERS.get(c["kind"])
    if out and drv is not None and hasattr(drv, "describe"):
        try:
            extra = drv.describe(c["settings"], c.get("secrets") or {},
                                 {u: out[u]["srcPath"] for u in out}) or {}
        except Exception as exc:  # noqa: BLE001 - the extras are a bonus: the poll's samples still count
            print(f"connection {c.get('name')!r}: describe: {type(exc).__name__}: {exc}"[:300], flush=True)
            extra = {}
        for u, more in extra.items():
            if u in out:
                out[u].update({k: v for k, v in more.items() if v not in (None, "")})
    triples = []
    for uri, tags in out.items():
        node = URIRef(uri)
        for tag, v in tags.items():
            if v not in (None, ""):
                triples += [(node, p, o) for p, o in ingest._tag_triples(tag, v)]
    if triples:
        app.store.add_many(triples)
    return out


def write_meta(app, c: dict, meta: dict) -> None:
    """What a driver says identifies each point (its names, facets, where it sits), as tags on the
    point's record beside the source's original name; additive, like every tag write."""
    from baler import ingest

    for point, tags in meta.items():
        clean = {k: v for k, v in tags.items() if v not in (None, "")}
        if clean:
            ingest.ingest_tags(app.store, f"{c['kind']}/{c['key']}/{point_name(point)}", clean)


@write_guard.as_machine("connector")  # what its server or device says (write_guard)
def run(app, c: dict) -> dict:
    """One poll of connection `c`: a failure is the connection's health, not an error. The connection
    (settings, secrets, watermark) is read again once the poll is ours: a copy taken before may be stale."""
    with app.fieldconn_lock:
        if c["id"] in app.fieldconn_running:
            return {"skipped": True, "reason": "already polling"}
        app.fieldconn_running.add(c["id"])
    start, cid = time.time(), c["id"]
    try:
        c = one(app, cid, with_secrets=True)
        if c is None:
            return {"skipped": True, "reason": "deleted"}
        recheck = None
        try:
            drv = driver(c["kind"])
            readings, state = drv.poll(c["settings"], c["secrets"], dict(c.get("state") or {}))
            errors = state.pop("errors", None)  # some items failed, the rest were read
            meta = state.pop("meta", None)  # {point: identification tags}, the first time a point is read
            warn = "; ".join(f"{k}: {v}" for k, v in errors.items())[:500] if errors else None
            due = False
            if hasattr(drv, "recheck"):  # the first poll reads everything: the first re-check is a day later
                rc = state.setdefault("recheck", {"at": time.time()})
                due = time.time() - (rc.get("at") or 0) >= RECHECK_EVERY_S
            n, _ = write(app, c, readings, state)
            if meta:
                write_meta(app, c, meta)
            if due:  # after the poll's samples are held, so they aren't taken for late ones
                recheck = _recheck(app, c, drv, state)
                n += write(app, c, recheck.pop("readings"), state)[0]
            err = None
        except Exception as exc:  # noqa: BLE001 - recorded on the connection, never raised into the loop
            n, err = 0, f"{type(exc).__name__}: {exc}"[:1000]  # room for a refused certificate's fingerprints and subject
        secs = round(time.time() - start, 3)
        with app.pool.connection() as conn:
            if err is None:
                conn.execute("UPDATE field_connections SET last_start = ?, last_ok = ?, last_seconds = ?, last_rows = ?, "
                             "last_warning = ? WHERE id = ?", (start, time.time(), secs, n, warn, c["id"]))
            else:
                conn.execute("UPDATE field_connections SET last_start = ?, last_error_at = ?, last_error = ?, "
                             "last_seconds = ? WHERE id = ?", (start, time.time(), err, secs, c["id"]))
                print(f"connection {c['name']!r}: {err}", flush=True)
        return {"ok": err is None, "error": err, "rows": n, "seconds": secs, **({"warning": warn} if err is None and warn else {}),
                **({"recheck": recheck["summary"]} if err is None and recheck else {})}
    finally:
        with app.fieldconn_lock:
            app.fieldconn_running.discard(cid)


def _recheck(app, c: dict, drv, state: dict) -> dict:
    """The driver's daily re-check, with what this node holds; its findings kept in state["recheck"]."""
    from baler.single import history as hist

    def held(point, start_ms, end_ms):
        with app.pool.connection() as conn:
            ts, _ = hist.read_arrays(conn, point_uri(c["kind"], c["key"], point_name(point)), start_ms, end_ms)
        return [int(t) for t in ts]
    try:
        readings, found = drv.recheck(c["settings"], c["secrets"], state, held)
    except Exception as exc:  # noqa: BLE001 - tried again the next day; the poll itself went well
        readings, found = [], {**(state.get("recheck") or {}), "at": time.time(),
                               "summary": f"re-check failed: {type(exc).__name__}: {exc}"[:300]}
    state["recheck"] = found
    return {"readings": readings, "summary": found.get("summary")}


def tick(app, now: float | None = None) -> list[str]:
    """Start a poll of each enabled connection that is due, each in its own thread."""
    now = now or time.time()
    started = []
    for c in connections(app, with_secrets=True):
        if not c["enabled"] or c["running"] or (c["next_run"] or 0) > now:
            continue
        with app.pool.connection() as conn:
            conn.execute("UPDATE field_connections SET next_run = ? WHERE id = ?",
                         (jobsmod.next_due(c["schedule"], now), c["id"]))
        threading.Thread(target=write_guard.machine_target("connector", run), args=(app, c), name=f"conn-{c['key'][:20]}", daemon=True).start()
        started.append(c["id"])
    return started


# ------------------------------------------------------------------ routes

def audit(app, who, action, target, detail=None, ok=True, error=None) -> None:
    text = None if detail is None else json.dumps(detail, default=str)[:4000]
    with app.pool.connection() as conn:
        conn.execute("INSERT INTO connector_audit (ts, who, action, target, detail, ok, error) VALUES (?,?,?,?,?,?,?)",
                     (time.time(), who, action, target, text, int(bool(ok)), error))


def _redact(req) -> dict | None:
    if not isinstance(req, dict):
        return None
    out = dict(req)
    if isinstance(out.get("secrets"), dict):
        out["secrets"] = {k: bool(v) for k, v in out["secrets"].items()}
    if isinstance(out.get("settings"), dict):  # a refused url with a password in it is audited without it
        out["settings"] = {k: _scrub(v) if isinstance(v, str) else v for k, v in out["settings"].items()}
    return out


def _scrub(text: str) -> str:
    text = re.sub(r"(://[^/@:\s]*):[^/@\s]*@", r"\1:***@", text)
    return re.sub(r"(?i)((?:^|[?&;\s])(?:password|passwd|pwd)=)[^&;\s]*", r"\1***", text)


def register(app) -> None:
    from baler.single import conn_obix, conn_opcua, conn_snmp, conn_sql
    from baler.single.app import caller, json_body, require, send_json
    from baler.single.connectors import AUDIT_SCHEMA
    from baler.single.edit import _who

    for m in (conn_sql, conn_opcua, conn_snmp, conn_obix):  # each imports its client library only when used: all are always listed
        DRIVERS[m.DRIVER.kind] = m.DRIVER
    conn_sql.PROTECTED.add(Path(app.data).resolve())  # no SQLite connection reads this node's own files
    with app.pool.connection() as conn:
        conn.execute(SCHEMA)
        conn.execute(AUDIT_SCHEMA)
    app.fieldconn_running = set()
    app.fieldconn_lock = threading.Lock()

    def guard(h, role, action, target, detail=None):
        claims = caller(h, app)
        got = require(h, app, role)
        if got is None and claims is not None:
            audit(app, _who(app, claims), action, target, _redact(detail), ok=False,
                  error="admins only" if role == "admin" else "operators and admins only")
        return got

    def body(h):
        try:
            return json_body(h)
        except ValueError as exc:  # refused after the role check, so a bad body from a viewer is still a 403
            return exc

    def target(req) -> str:
        return f"{req.get('kind') or '?'}:{req.get('name') or req.get('id') or '?'}" if isinstance(req, dict) else "?"

    def parts(path) -> tuple[str, str]:
        p = path.strip("/").split("/")
        return (p[2] if len(p) > 2 else ""), (p[3] if len(p) > 3 else "")

    @app.route("GET", "/connectors/sources")
    def list_conns(h, app, path, query, body_):
        if not require(h, app, "operator"):
            return
        kinds = [{"kind": d.kind, "title": d.title, "fields": d.fields, "secrets": list(d.secrets),
                  "browse": hasattr(d, "browse"), "available": getattr(d, "available", lambda: None)()}
                 for d in DRIVERS.values()]
        send_json(h, 200, {"connections": connections(app), "kinds": kinds})

    @app.route("POST", "/connectors/sources")
    def save_conn(h, app, path, query, body_):
        req = body(h)
        claims = guard(h, "admin", "source save", target(req), req if isinstance(req, dict) else None)
        if not claims:
            return
        who = _who(app, claims)
        try:
            if isinstance(req, Exception):
                raise req
            c, old = prepare(app, req)
            out = save(app, c, who)
        except (ValueError, TypeError, LookupError) as exc:
            audit(app, who, "source save", target(req), _redact(req), ok=False, error=str(exc))
            send_json(h, 404 if isinstance(exc, LookupError) else 400, {"error": str(exc)})
            return
        audit(app, who, "source save", f"{c['kind']}:{c['name']}",
              {"before": public(old) if old else None, "after": public(c)})
        send_json(h, 200, out)

    @app.route("POST", "/connectors/sources/", "/connectors/sources/test", "/connectors/sources/{id}/(poll|browse|pin)")
    def post_one(h, app, path, query, body_):
        cid, action = parts(path)
        if cid == "test" and not action:
            req = body(h)
            claims = guard(h, "admin", "source test", target(req), req if isinstance(req, dict) else None)
            if not claims:
                return
            who = _who(app, claims)
            try:
                if isinstance(req, Exception):
                    raise req
                c, _ = prepare(app, req)
                got = driver(c["kind"]).test(c["settings"], c["secrets"])
                out = {"ok": True, **got}
            except LookupError as exc:
                send_json(h, 404, {"error": str(exc)})
                return
            except (ValueError, TypeError) as exc:
                audit(app, who, "source test", target(req), _redact(req), ok=False, error=str(exc))
                send_json(h, 400, {"error": str(exc)})
                return
            except Exception as exc:  # noqa: BLE001 - the device's answer, said plainly
                out = {"ok": False, "error": f"{type(exc).__name__}: {exc}"[:500]}
            audit(app, who, "source test", target(req), None, ok=out["ok"], error=out.get("error"))
            send_json(h, 200, out)
            return
        if action not in ("poll", "browse", "pin"):
            send_json(h, 404, {"error": "POST /connectors/sources/<id>/poll, /browse or /pin"})
            return
        role = "operator" if action == "poll" else "admin"
        if action == "pin":
            req = body(h)
            claims = guard(h, role, "source pin", cid, req if isinstance(req, dict) else None)
            if claims:
                _pin(h, app, cid, req, _who(app, claims))
            return
        req = body(h)
        claims = guard(h, role, f"source {action}", cid)
        if not claims:
            return
        c = one(app, cid, with_secrets=True)
        if c is None:
            send_json(h, 404, {"error": "no connection with that id"})
            return
        who = _who(app, claims)
        if action == "poll":
            out = run(app, c)
            audit(app, who, "source poll", f"{c['kind']}:{c['name']}", None, ok=out.get("ok", True), error=out.get("error"))
            send_json(h, 200, out)
            return
        drv = driver(c["kind"])
        if not hasattr(drv, "browse"):
            send_json(h, 400, {"error": f"{c['kind']} connections can't be browsed"})
            return
        at = (req.get("at") if isinstance(req, dict) else None) or None
        try:
            send_json(h, 200, {"items": drv.browse(c["settings"], c["secrets"], at)})
        except Exception as exc:  # noqa: BLE001 - the device's answer
            send_json(h, 502, {"error": f"{type(exc).__name__}: {exc}"[:500]})

    def _pin(h, app, cid, req, who):
        """Accept the server's own certificate for this one connection: its SHA-256 fingerprint is stored and
        pinned (only that certificate is accepted after); null forgets it. Audited, before and after."""
        c = one(app, cid, with_secrets=True)
        if c is None:
            send_json(h, 404, {"error": "no connection with that id"})
            return
        tgt = f"{c['kind']}:{c['name']}"
        try:
            if not getattr(driver(c["kind"]), "pins_tls", False):
                raise ValueError(f"{c['kind']} connections don't take a certificate fingerprint")
            if not isinstance(req, dict) or "fingerprint" not in req:
                raise ValueError('send {"fingerprint": "AB:CD:..."} (the SHA-256 the refusal showed), or null to forget it')
            from baler.single import tlspin

            fp = tlspin.normalize(req["fingerprint"]) if req["fingerprint"] else None
        except ValueError as exc:
            audit(app, who, "source pin", tgt, _redact(req), ok=False, error=str(exc))
            send_json(h, 400, {"error": str(exc)})
            return
        settings = {k: v for k, v in c["settings"].items() if k not in ("tls_pin", "verify_tls")}
        if fp:
            settings["tls_pin"] = fp
        with app.pool.connection() as conn:
            conn.execute("UPDATE field_connections SET settings = ?, changed_by = ?, changed_at = ? WHERE id = ?",
                         (json.dumps(settings), who, time.time(), cid))
        audit(app, who, "source pin", tgt, {"before": c["settings"].get("tls_pin"), "after": fp})
        send_json(h, 200, one(app, cid))

    @app.route("DELETE", "/connectors/sources/", "/connectors/sources/{id}")
    def del_conn(h, app, path, query, body_):
        cid, _ = parts(path)
        claims = guard(h, "admin", "source delete", cid)
        if not claims:
            return
        c = one(app, cid)
        if c is None:
            send_json(h, 404, {"error": "no connection with that id"})
            return
        with app.pool.connection() as conn:
            conn.execute("DELETE FROM field_connections WHERE id = ?", (cid,))
        audit(app, _who(app, claims), "source delete", f"{c['kind']}:{c['name']}", public(c))
        send_json(h, 200, {"deleted": 1})
