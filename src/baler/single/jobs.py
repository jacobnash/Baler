"""
Scheduled jobs for single-node Baler: console code that runs on its own, on
a schedule. SkySpark's tasks (and the older jobs) are Axon on a timer; here
a job is Python, the same code the console runs, with the same API
(read_all, his_read, derive, fn.<saved function>, ...).

    schedule:  "every 15min" | "every 1h" | "every 30s" | "every 1day" | "daily 06:00" (UTC)
    code:      derive("AHU-1 supply/return delta", his["sat"] - his["rat"], unit="°F")

A job's code also sees `last_run` (the previous successful run's start, an
ISO string, or None on the first run) and `now` (this run's start), so a
computed history can recompute only what is new:

    start = last_run or "2026-01-01"
    ...

    GET  /jobs                 GET /jobs/<id>/runs
    POST /jobs {name, code, schedule, enabled[, id]}      (admin)
    DELETE /jobs/<id>          POST /jobs/<id>/run        (admin)

A run's outcome (ok, error, seconds, a one-line summary) is kept: the last
50 per job. One run of a job at a time; a job still running when it is due
again is skipped, not queued.
"""

from __future__ import annotations

import re
import threading
import time
import uuid
from datetime import datetime, timedelta, timezone

from baler.single import write_guard

_EVERY = re.compile(r"^every\s+(\d+)\s*(s|sec|min|h|hr|hour|day|d)$")
_DAILY = re.compile(r"^daily\s+([01]\d|2[0-3]):([0-5]\d)$")
_UNIT = {"s": 1, "sec": 1, "min": 60, "h": 3600, "hr": 3600, "hour": 3600, "day": 86400, "d": 86400}
KEEP_RUNS = 50
MIN_EVERY_S = 10


def parse_schedule(text: str) -> tuple[str, int]:
    """("every", seconds) or ("daily", minute of the day, UTC); ValueError if neither."""
    s = (text or "").strip().lower()
    m = _EVERY.match(s)
    if m:
        secs = int(m.group(1)) * _UNIT[m.group(2)]
        if secs < MIN_EVERY_S:
            raise ValueError(f"the shortest schedule is every {MIN_EVERY_S}s")
        return "every", secs
    m = _DAILY.match(s)
    if m:
        return "daily", int(m.group(1)) * 60 + int(m.group(2))
    raise ValueError('a schedule is "every <n>s|min|h|day" or "daily HH:MM" (UTC)')


def next_due(schedule: str, after: float) -> float:
    """The first time strictly after `after` (epoch seconds) the job is due."""
    kind, n = parse_schedule(schedule)
    if kind == "every":
        return after + n
    d = datetime.fromtimestamp(after, timezone.utc)
    due = d.replace(hour=n // 60, minute=n % 60, second=0, microsecond=0)
    if due.timestamp() <= after:
        due += timedelta(days=1)
    return due.timestamp()


_COLS = ("id", "name", "code", "schedule", "enabled", "created_at", "created_by", "next_run",
         "last_start", "last_ok", "last_error", "last_seconds", "last_summary", "last_success")
VIEWER_HIDDEN = {"code", "created_by", "last_error"}


def jobs(app) -> list[dict]:
    with app.pool.connection() as conn:
        rows = conn.execute(f"SELECT {', '.join(_COLS)} FROM jobs ORDER BY name").fetchall()
    out = []
    for r in rows:
        j = dict(zip(_COLS, r))
        j["enabled"] = bool(j["enabled"])
        j["last_ok"] = None if j["last_ok"] is None else bool(j["last_ok"])
        j["running"] = j["id"] in app.jobs_running
        out.append(j)
    return out


def get(app, job_id: str) -> dict | None:
    return next((j for j in jobs(app) if j["id"] == job_id), None)


def save(app, req: dict, user: str | None) -> dict:
    name, code = str(req.get("name", "")).strip(), str(req.get("code", ""))
    schedule = str(req.get("schedule", "")).strip()
    if not name or not code.strip():
        raise ValueError("a job needs a name and code")
    parse_schedule(schedule)
    compile(code, "<job>", "exec")  # SyntaxError -> 400
    jid = str(req.get("id") or uuid.uuid4())
    enabled = 1 if req.get("enabled", True) else 0
    now = time.time()
    with app.pool.connection() as conn, conn.transaction():
        old = conn.execute("SELECT schedule, next_run FROM jobs WHERE id = ?", (jid,)).fetchone()
        nxt = old[1] if old and old[0] == schedule and old[1] else next_due(schedule, now)
        if old:
            conn.execute("UPDATE jobs SET name = ?, code = ?, schedule = ?, enabled = ?, next_run = ? WHERE id = ?",
                         (name, code, schedule, enabled, nxt, jid))
        else:
            conn.execute("INSERT INTO jobs (id, name, code, schedule, enabled, created_at, created_by, next_run) "
                         "VALUES (?,?,?,?,?,?,?,?)", (jid, name, code, schedule, enabled, now, user, nxt))
    return get(app, jid)


def _summary(res: dict) -> str:
    if not res.get("ok"):
        return ""
    kind = res.get("kind")
    if kind in ("table", "summary"):
        s = res.get("summary") or {}
        return f"{s.get('rows', 0)} rows x {s.get('columns', 0)} columns"
    if kind == "value":
        return repr(res.get("value"))[:200]
    out = (res.get("stdout") or "").strip().splitlines()
    return out[-1][:200] if out else "done"


def run(app, job: dict, now: float | None = None) -> dict:
    """Run one job now (in the console's worker) and record the outcome.
    Returns the run record, or {"skipped": True} if it is already running."""
    with app.jobs_lock:
        if job["id"] in app.jobs_running:
            return {"skipped": True, "reason": "already running"}
        app.jobs_running.add(job["id"])
    start = now or time.time()
    try:
        variables = {"last_run": (datetime.fromtimestamp(job["last_success"], timezone.utc).isoformat()
                                  if job.get("last_success") else None),
                     "now": datetime.fromtimestamp(start, timezone.utc).isoformat(), "job_name": job["name"]}
        from baler.single import history as hist

        try:  # the job's writes, whoever starts it (the scheduler or an admin's run): audited as the job's
            with hist.writer("machine", f"job {job['name']}"):
                res = app.console.run(job["code"], None, fmt="summary", variables=variables)
        except Exception as exc:  # noqa: BLE001 - a job that can't even start is a failed run
            res = {"ok": False, "error": f"{type(exc).__name__}: {exc}"}
        secs = round(time.time() - start, 3)
        ok = bool(res.get("ok"))
        err = None if ok else (res.get("error") or "failed")
        summary = _summary(res)
        with app.pool.connection() as conn, conn.transaction():
            conn.execute("UPDATE jobs SET last_start = ?, last_ok = ?, last_error = ?, last_seconds = ?, "
                         "last_summary = ?, last_success = CASE WHEN ? THEN ? ELSE last_success END WHERE id = ?",
                         (start, int(ok), err, secs, summary, int(ok), start, job["id"]))
            conn.execute("INSERT INTO job_runs (job_id, started_at, seconds, ok, error, summary) VALUES (?,?,?,?,?,?)",
                         (job["id"], start, secs, int(ok), err, summary))
            conn.execute("DELETE FROM job_runs WHERE job_id = ? AND id NOT IN (SELECT id FROM job_runs "
                         "WHERE job_id = ? ORDER BY id DESC LIMIT ?)", (job["id"], job["id"], KEEP_RUNS))
        if not ok:
            print(f"job {job['name']!r} failed: {err}", flush=True)
        return {"job_id": job["id"], "started_at": start, "seconds": secs, "ok": ok, "error": err,
                "summary": summary, "traceback": res.get("traceback"), "stdout": (res.get("stdout") or "")[-4000:]}
    finally:
        with app.jobs_lock:
            app.jobs_running.discard(job["id"])


def runs(app, job_id: str) -> list[dict]:
    with app.pool.connection() as conn:
        rows = conn.execute("SELECT started_at, seconds, ok, error, summary FROM job_runs WHERE job_id = ? "
                            "ORDER BY id DESC", (job_id,)).fetchall()
    return [{"started_at": r[0], "seconds": r[1], "ok": bool(r[2]), "error": r[3], "summary": r[4]} for r in rows]


def tick(app, now: float | None = None) -> list[str]:
    """Start every enabled job that is due, each on its own thread; returns
    the ids started. Called by the scheduler loop every few seconds."""
    now = now or time.time()
    started = []
    for job in jobs(app):
        if not job["enabled"] or job["running"] or (job["next_run"] or 0) > now:
            continue
        with app.pool.connection() as conn, conn.transaction():
            conn.execute("UPDATE jobs SET next_run = ? WHERE id = ?", (next_due(job["schedule"], now), job["id"]))
        threading.Thread(target=write_guard.machine_target("engine", run), args=(app, job, now), name=f"job-{job['name'][:20]}", daemon=True).start()
        started.append(job["id"])
    return started


def register(app) -> None:
    from baler.single.app import json_body, require, require_code, send_json

    app.jobs_running = set()
    app.jobs_lock = threading.Lock()

    # QA A4: a viewer sees that a job ran and how it went, not its code, who wrote it or its error
    # text (a traceback can quote the code, a path or a credential the script used)
    @app.route("GET", "/jobs")
    def list_jobs(h, app, path, query, body):
        claims = require(h, app)
        if claims:
            out = jobs(app)
            if claims.get("role") == "viewer":
                out = [{k: v for k, v in j.items() if k not in VIEWER_HIDDEN} for j in out]
            send_json(h, 200, out)

    @app.route("GET", "/jobs/", "/jobs/{id}/runs")
    def job_runs(h, app, path, query, body):
        claims = require(h, app)
        if not claims:
            return
        parts = path.strip("/").split("/")
        if len(parts) == 3 and parts[2] == "runs":
            out = runs(app, parts[1])
            if claims.get("role") == "viewer":
                out = [{k: v for k, v in r.items() if k != "error"} for r in out]
            send_json(h, 200, out)
        else:
            send_json(h, 404, {"error": "GET /jobs/<id>/runs"})

    @app.route("POST", "/jobs")
    def save_job(h, app, path, query, body):
        claims = require_code(h, app)  # a job is code: admin and the code grant
        if not claims:
            return
        try:
            from baler.single.edit import (
                _who as who_is,  # a key by its name, never its id
            )
            send_json(h, 200, save(app, json_body(h), who_is(app, claims) or claims.get("sub")))
        except (ValueError, SyntaxError) as exc:
            send_json(h, 400, {"error": str(exc)})

    @app.route("POST", "/jobs/", "/jobs/{id}/run")
    def run_job(h, app, path, query, body):
        if not require(h, app, "admin"):
            return
        parts = path.strip("/").split("/")
        job = get(app, parts[1]) if len(parts) == 3 and parts[2] == "run" else None
        if job is None:
            send_json(h, 404, {"error": "no such job (POST /jobs/<id>/run)"})
            return
        send_json(h, 200, run(app, job))

    @app.route("DELETE", "/jobs/", "/jobs/{id}")
    def del_job(h, app, path, query, body):
        if not require(h, app, "admin"):
            return
        jid = path.strip("/").split("/")[1]
        with app.pool.connection() as conn, conn.transaction():
            n = conn.execute("DELETE FROM jobs WHERE id = ?", (jid,)).rowcount
            conn.execute("DELETE FROM job_runs WHERE job_id = ?", (jid,))
        send_json(h, 200 if n else 404, {"deleted": n} if n else {"deleted": 0, "error": "no such job"})
