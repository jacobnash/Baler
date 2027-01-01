"""
Continuous Haystack pull for single-node Baler: another Haystack server
(Haxall, SkySpark, another Baler) as a source on a schedule. SkySpark's
Haystack connector does this with conn points. Here a source is one row,
and each run is the migration pull (`baler.single.pull`): records come in
typed, history comes in from each point's checkpoint (only what's new), and
every run checks what it holds against the source and writes the report.

    POST /sources {name, url, username, password, point_filter?, equip_filter?, since?, schedule?, enabled?,
                   overlap_s?, recheck_days?}
    GET  /sources            (no passwords)        POST /sources/<id>/run
    DELETE /sources/<id>     GET /sources/<id>/report   the last run's report (markdown)
    POST /sources/<id>/pin {fingerprint}   accept a Niagara station's own certificate (null: forget it)

All admin-only; saves and pins go into the connectors' audit (GET /connectors/audit), passwords left out.
`overlap_s`: each run reads every point again from this long before its checkpoint (default
BALER_PULL_OVERLAP_S, 3600 s). `recheck_days`: for a Niagara (nhaystack) station, once a day the last
this-many days are counted per point and day on the station against what is held, and the days that grew
are read again (default 7; 0 turns it off; baler.single.niagara_pull). HTTPS is always verified: a
station's self-signed certificate is refused with its fingerprint until an admin accepts it here
(baler.single.tlspin); a pinned certificate is used for Niagara stations only (the ordinary Haystack client
checks certificates the ordinary way). A new url drops the accepted certificate.

The password is kept in the database file, readable by whoever can read
/data (as the source's own credentials are on any connector). Use an
account that can only read.
"""

from __future__ import annotations

import re
import threading
import time
import uuid
from datetime import datetime, timezone
from pathlib import Path

from baler.single import jobs as jobsmod
from baler.single import write_guard

_COLS = ("id", "name", "url", "username", "password", "point_filter", "equip_filter", "since", "schedule", "enabled",
         "created_at", "next_run", "last_start", "last_ok", "last_error", "last_seconds", "last_summary", "tls_pin",
         "overlap_s", "recheck_days")
MAX_OVERLAP_S = 7 * 86400
MAX_RECHECK_DAYS = 31


def _key(name: str) -> str:
    return re.sub(r"[^a-z0-9_-]+", "-", name.lower()).strip("-")[:40] or "source"


def sources(app, with_password: bool = False) -> list[dict]:
    with app.pool.connection() as conn:
        rows = conn.execute(f"SELECT {', '.join(_COLS)} FROM haystack_sources ORDER BY name").fetchall()
        # each source's history is complete to its oldest point checkpoint
        conn_rows = {}
        for r in rows:
            key = _key(r[1])
            conn_rows[key] = conn.execute("SELECT MIN(last_pulled_ts), COUNT(*) FROM haystack_pull_checkpoint "
                                          "WHERE point_uri LIKE ?", (f"urn:point:haystack/{key}/%",)).fetchone()
    out = []
    for r in rows:
        s = dict(zip(_COLS, r))
        s["enabled"] = bool(s["enabled"])
        s["last_ok"] = None if s["last_ok"] is None else bool(s["last_ok"])
        s["key"] = _key(s["name"])
        s["running"] = s["id"] in app.sources_running
        s.update(_progress(conn_rows.get(s["key"]), s))
        if not with_password:
            s.pop("password")
        out.append(s)
    return out


def _progress(row, s: dict, now: float | None = None) -> dict:
    """complete_to: every point's history is held up to here; behind_s: how far that trails now;
    state: failing (the last run failed), behind (more than two runs' worth), ok, or not run yet."""
    now = now or time.time()
    complete_to = row[0] if row and row[1] else None
    if complete_to is None:
        return {"complete_to": None, "behind_s": None, "points_tracked": 0,
                "state": "failing" if s.get("last_ok") is False else "not run yet"}
    behind = max(0.0, now - complete_to)
    try:
        kind, n = jobsmod.parse_schedule(s["schedule"])
        every = n if kind == "every" else 86400
    except ValueError:
        every = 900
    late = behind > 2 * max(every, 900) + (s.get("last_seconds") or 0)
    return {"complete_to": complete_to, "behind_s": round(behind), "points_tracked": row[1],
            "state": "failing" if s.get("last_ok") is False else "behind" if late else "ok"}


def save(app, req: dict) -> dict:
    name, url = str(req.get("name", "")).strip(), str(req.get("url", "")).strip()
    user = str(req.get("username", "")).strip()
    if not name or not url.startswith(("http://", "https://")) or not user:
        raise ValueError("a source needs name, url (http/https, e.g. http://host:8080/api/demo) and username")
    schedule = str(req.get("schedule") or "every 15min")
    jobsmod.parse_schedule(schedule)
    since = str(req.get("since") or "2000-01-01")
    datetime.fromisoformat(since)  # ValueError -> 400
    from baler.single.fieldconn import whole

    sid = str(req.get("id") or uuid.uuid4())
    overlap = None if req.get("overlap_s") in (None, "") else whole(req["overlap_s"], "overlap_s", 0, MAX_OVERLAP_S, 0)
    recheck = whole(req.get("recheck_days"), "recheck_days", 0, MAX_RECHECK_DAYS, 7)
    with app.pool.connection() as conn, conn.transaction():
        old = conn.execute("SELECT password, url, tls_pin FROM haystack_sources WHERE id = ?", (sid,)).fetchone()
        if old and old[1] != url and not req.get("password"):  # a stored password goes only to its own server
            raise ValueError("the url changed: the stored password isn't sent to a new server; enter the password again")
        password = req.get("password") or (old[0] if old else None)
        if not password:
            raise ValueError("a source needs a password")
        pin = old[2] if old and old[1] == url else None  # an accepted certificate belongs to its server
        conn.execute(
            "INSERT INTO haystack_sources (id, name, url, username, password, point_filter, equip_filter, since, "
            "schedule, enabled, created_at, next_run, overlap_s, recheck_days, tls_pin) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?) "
            "ON CONFLICT (id) DO UPDATE SET "
            "name=excluded.name, url=excluded.url, username=excluded.username, password=excluded.password, "
            "point_filter=excluded.point_filter, equip_filter=excluded.equip_filter, since=excluded.since, "
            "schedule=excluded.schedule, enabled=excluded.enabled, overlap_s=excluded.overlap_s, "
            "recheck_days=excluded.recheck_days, tls_pin=excluded.tls_pin",
            (sid, name, url, user, password, str(req.get("point_filter") or "point"),
             str(req.get("equip_filter") or "site or equip"), since, schedule, 1 if req.get("enabled", True) else 0,
             time.time(), time.time(), overlap, recheck, pin))
    return next(s for s in sources(app) if s["id"] == sid)


def test(app, req: dict) -> dict:
    """Sign in as a run would and read what the server says it is, and whether this user sees points there. Stores
    nothing. A stored password goes only to its own server (as in save)."""
    from baler.single import niagara_pull, pull

    url, user = str(req.get("url") or "").strip(), str(req.get("username") or "").strip()
    old = next((s for s in sources(app, with_password=True) if s["id"] == str(req.get("id") or "") and s["url"] == url), {})
    password = str(req.get("password") or old.get("password") or "")
    if not url.startswith(("http://", "https://")) or not user or not password:
        raise ValueError("a test needs the url (http/https), the username and the password")
    refused: list = []
    try:
        found = niagara_pull.probe(url, user, password, old.get("tls_pin"), refused)
        if refused and not pull._trusted(url):
            raise refused[0]
        if found:
            return {"ok": True, "detail": f"signed in to {found[1].get('serverName') or 'a Niagara station'} (nhaystack)"}
        import openhay as oh

        client = oh.Client(url)
        client.login(user, password)
        about, points = client.about(), client.read(str(req.get("point_filter") or "point"), limit=100)
    except Exception as exc:  # noqa: BLE001 - whatever is wrong is the answer
        return {"ok": False, "error": f"{type(exc).__name__}: {exc}"[:1000]}
    about, n = dict(next(iter(about), {})) if not isinstance(about, dict) else about, len(list(points))
    return {"ok": True, "detail": f"signed in to {about.get('serverName') or about.get('productName') or 'a Haystack server'}; this user sees "
            + ("100 or more points" if n >= 100 else f"{n} points" if n else "no points: check its rights and the point filter")}


def pin(app, src: dict, fingerprint) -> dict:
    """Accept (or, with None, forget) the station's own certificate for this one source."""
    from baler.single import tlspin

    fp = tlspin.normalize(fingerprint) if fingerprint else None
    with app.pool.connection() as conn:
        conn.execute("UPDATE haystack_sources SET tls_pin = ? WHERE id = ?", (fp, src["id"]))
    return next(s for s in sources(app) if s["id"] == src["id"])


def report_path(app, src: dict) -> Path:
    return Path(app.data) / "reports" / f"pull-{_key(src['name'])}.md"


@write_guard.as_machine("source")  # what its server or device says (write_guard)
def run(app, src: dict) -> dict:
    from baler.single import pull

    with app.jobs_lock:
        if src["id"] in app.sources_running:
            return {"skipped": True, "reason": "already running"}
        app.sources_running.add(src["id"])
    start = time.time()
    try:
        report = report_path(app, src)
        from baler.single import history as hist

        try:  # the source's pull, whoever starts it: a restated reading is the source's, audited per run
            with hist.writer("machine", f"source {src['name']}"):
                code = pull.run(app, src["url"], src["username"], src["password"], _key(src["name"]),
                                datetime.fromisoformat(src["since"]).replace(tzinfo=timezone.utc),
                                src["point_filter"], src["equip_filter"], report, overlap_s=src.get("overlap_s"),
                                tls_pin=src.get("tls_pin"),
                                recheck_days=7 if src.get("recheck_days") is None else src["recheck_days"])
            ok, err = code == 0, None if code == 0 else "the check found differences (see the report)"
            summary = _summary(report)
        except Exception as exc:  # noqa: BLE001 - recorded on the source
            ok, err, summary = False, f"{type(exc).__name__}: {exc}"[:1000], ""  # a refused certificate's fingerprint fits
        secs = round(time.time() - start, 2)
        with app.pool.connection() as conn:
            conn.execute("UPDATE haystack_sources SET last_start = ?, last_ok = ?, last_error = ?, last_seconds = ?, "
                         "last_summary = ? WHERE id = ?", (start, int(ok), err, secs, summary, src["id"]))
        if not ok:
            print(f"source {src['name']!r}: {err}", flush=True)
        return {"ok": ok, "error": err, "seconds": secs, "summary": summary}
    finally:
        with app.jobs_lock:
            app.sources_running.discard(src["id"])


def _summary(report: Path) -> str:
    import json

    try:
        o = json.loads(report.with_suffix(".json").read_text())
    except (OSError, ValueError):
        return ""
    p = o.get("pulled") or {}
    rec = p.get("records") or {}
    n = sum(v for v in rec.values() if isinstance(v, int)) if isinstance(rec, dict) else rec
    rc = o.get("recheck") or {}
    late = f"; {rc['summary']}" if (rc.get("ran") or rc.get("failed")) and rc.get("summary") else ""
    return f"{n} records, {p.get('history_points', 0)} history points{late}"


def tick(app, now: float | None = None) -> list[str]:
    now = now or time.time()
    started = []
    for s in sources(app, with_password=True):
        if not s["enabled"] or s["running"] or (s["next_run"] or 0) > now:
            continue
        with app.pool.connection() as conn:
            conn.execute("UPDATE haystack_sources SET next_run = ? WHERE id = ?",
                         (jobsmod.next_due(s["schedule"], now), s["id"]))
        threading.Thread(target=write_guard.machine_target("source", run), args=(app, s), name=f"pull-{s['name'][:20]}", daemon=True).start()
        started.append(s["id"])
    return started


def register(app) -> None:
    from baler.single.app import caller, json_body, require, send_json
    from baler.single.edit import _who
    from baler.single.fieldconn import audit

    app.sources_running = set()

    def _one(path: str) -> tuple[dict | None, str]:
        parts = path.strip("/").split("/")
        sid, action = parts[1] if len(parts) > 1 else "", parts[2] if len(parts) > 2 else ""
        return next((s for s in sources(app, with_password=True) if s["id"] == sid), None), action

    @app.route("GET", "/sources")
    def list_sources(h, app, path, query, body):
        if require(h, app, "admin"):
            send_json(h, 200, sources(app))

    def _admin(h, action, target):
        """The caller's claims if an admin; a refusal of anyone signed in is audited, like the connectors'."""
        claims = caller(h, app)
        got = require(h, app, "admin")
        if got is None and claims is not None:
            audit(app, _who(app, claims), action, target, ok=False, error="admins only")
        return got

    def _public(s):
        return {k: v for k, v in (s or {}).items() if k in ("name", "url", "username", "point_filter", "equip_filter", "since",
                                                          "schedule", "enabled", "overlap_s", "recheck_days", "tls_pin")}

    @app.route("POST", "/sources")
    def save_source(h, app, path, query, body):
        claims = _admin(h, "source save", "haystack:?")
        if not claims:
            return
        who = _who(app, claims)
        try:
            req = json_body(h)
            before = next((s for s in sources(app) if s["id"] == str(req.get("id"))), None) if req.get("id") else None
            out = save(app, req)
        except (ValueError, AttributeError) as exc:
            audit(app, who, "source save", "haystack:?", None, ok=False, error=str(exc))
            send_json(h, 400, {"error": str(exc)})
            return
        audit(app, who, "source save", f"haystack:{out['name']}", {"before": _public(before) or None, "after": _public(out)})
        send_json(h, 200, out)

    @app.route("POST", "/sources/test")
    def test_source(h, app, path, query, body):
        claims = _admin(h, "source test", "haystack:?")
        if not claims:
            return
        req = json_body(h)
        try:
            out = test(app, req if isinstance(req, dict) else {})
        except ValueError as exc:
            send_json(h, 400, {"error": str(exc)})
            return
        audit(app, _who(app, claims), "source test", f"haystack:{req.get('name') or req['url']}", {"url": req["url"]}, ok=out["ok"], error=out.get("error"))
        send_json(h, 200, out)

    @app.route("POST", "/sources/", "/sources/{id}/(run|pin)")
    def run_source(h, app, path, query, body):
        src, action = _one(path)
        if action == "pin":
            claims = _admin(h, "source pin", f"haystack:{src['name'] if src else '?'}")
            if not claims:
                return
            who = _who(app, claims)
            if src is None:
                send_json(h, 404, {"error": "no such source"})
                return
            try:
                req = json_body(h)
                if not isinstance(req, dict) or "fingerprint" not in req:
                    raise ValueError('send {"fingerprint": "AB:CD:..."} (the SHA-256 the refusal showed), or null to forget it')
                out = pin(app, src, req["fingerprint"])
            except ValueError as exc:
                audit(app, who, "source pin", f"haystack:{src['name']}", None, ok=False, error=str(exc))
                send_json(h, 400, {"error": str(exc)})
                return
            audit(app, who, "source pin", f"haystack:{src['name']}", {"before": src.get("tls_pin"), "after": out["tls_pin"]})
            send_json(h, 200, out)
            return
        if not require(h, app, "admin"):
            return
        if src is None or action != "run":
            send_json(h, 404, {"error": "a source is run or its certificate accepted by its own address (run, pin)"})
            return
        send_json(h, 200, run(app, src))

    @app.route("GET", "/sources/", "/sources/{id}/report")
    def get_report(h, app, path, query, body):
        if not require(h, app, "admin"):
            return
        src, action = _one(path)
        rp = report_path(app, src) if src is not None and action == "report" else None
        if rp is None or not rp.exists():
            send_json(h, 404, {"error": "no report yet (GET /sources/<id>/report)"})
            return
        data = rp.read_bytes()
        h.send_response(200)
        h.send_header("Content-Type", "text/markdown; charset=utf-8")
        h.send_header("Content-Length", str(len(data)))
        h.end_headers()
        h.wfile.write(data)

    @app.route("DELETE", "/sources/", "/sources/{id}")
    def del_source(h, app, path, query, body):
        src, _ = _one(path)
        claims = _admin(h, "source delete", f"haystack:{src['name'] if src else '?'}")
        if not claims:
            return
        sid = path.strip("/").split("/")[1]
        with app.pool.connection() as conn:
            n = conn.execute("DELETE FROM haystack_sources WHERE id = ?", (sid,)).rowcount
        if n and src:
            audit(app, _who(app, claims), "source delete", f"haystack:{src['name']}", _public(src))
        send_json(h, 200 if n else 404, {"deleted": n} if n else {"deleted": 0, "error": "no such source"})
