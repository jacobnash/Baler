"""The System page (#554): backups, updates, disk space and whether each part of the server is working.

    GET  /system                 admin
    POST /system/update-check    admin: ask GitHub which release is the newest, now. Baler never asks by itself

Backups are made and tested on the host (`python -m baler.single backup` and `restore`), which leave a note in the
data directory (backup.note); this page reads it. A copy made any other way isn't seen here, and the page says so.
"""

from __future__ import annotations

import json
import re
import shutil
import threading
import time
import urllib.parse
import urllib.request
from pathlib import Path

RELEASES = "https://github.com/jacobnash/Baler/releases"
LATEST = "https://api.github.com/repos/jacobnash/Baler/releases/latest"
LOW_DISK = 0.1  # ours: less than this much of the disk free is said as a warning
# the background threads (App.start_background and what it starts), and what stops when one is gone
THREADS = (("compact", "Storing readings compactly"), ("rules", "Checking alarm rules"),
           ("calcs-fast", "Calculations"), ("calcs-slow", "Long calculations"),
           ("jobs", "Jobs, reports, findings and polled sources"), ("notify", "Alarm notifications"),
           ("weather", "Weather"), ("writes", "Ending timed commands"), ("audit-forward", "Sending the audit to a log server"))


def _size(root: Path) -> int:
    total = 0
    for p in root.rglob("*"):
        try:
            total += p.lstat().st_size if not p.is_dir() else 0
        except OSError:  # gone since it was listed
            continue
    return total


def services(app) -> list[dict]:
    """[{name, state: ok|off|problem, detail}] as this process sees itself now."""
    alive = {t.name for t in threading.enumerate()}
    out = [{"name": what, "state": "ok" if name in alive else "problem",
            "detail": "running" if name in alive else "stopped: restart Baler"} for name, what in THREADS]
    if app.mqtt is None:
        out.append({"name": "MQTT broker", "state": "off", "detail": "off"})
    else:
        n = app.mqtt.stats
        out.append({"name": "MQTT broker", "state": "ok" if "mqtt-broker" in alive else "problem",
                    "detail": f"{n['messages']} messages since the start, {n['errors']} not understood, {n['refused']} refused"})
    if app.windrow.settings()["enabled"]:
        fault, up = app.windrow.current(), app.windrow.running()
        out.append({"name": "BACnet and Modbus driver", "state": "ok" if up and not fault else "problem",
                    "detail": "running" if up and not fault else "not running: see the Connectors page"})
    else:
        out.append({"name": "BACnet and Modbus driver", "state": "off", "detail": "off"})
    from baler.single import fieldconn

    with app.pool.connection() as conn:
        jobs = conn.execute("SELECT count(*), sum(last_ok = 0) FROM jobs WHERE enabled = 1").fetchone()
        pulls = conn.execute("SELECT count(*), sum(last_ok = 0) FROM haystack_sources WHERE enabled = 1").fetchone()
    polled = [c for c in fieldconn.connections(app) if c["enabled"]]
    for name, n, bad in (("Jobs", jobs[0], jobs[1] or 0), ("Haystack sources", pulls[0], pulls[1] or 0),
                         ("Polled connections", len(polled), sum(c["health"] == "failing" for c in polled))):
        out.append({"name": name, "state": "off" if not n else "problem" if bad else "ok",
                    "detail": f"{n} on, {bad} failed at the last run" if n else "none"})
    return out


def retention() -> list[dict]:
    from baler import auth
    from baler.single import calcs, jobs, throttle

    return [{"what": "Readings", "kept": "without limit"},
            {"what": "Findings, alarms, commands, and changes to records and stored readings", "kept": "without limit"},
            {"what": "Sign-ins and refusals", "kept": f"the newest {throttle.KEEP:,} of each kind; Console runs without limit"},
            {"what": "Changes to users and API keys", "kept": f"the newest {throttle.KEEP:,}"},
            {"what": "Deleted calculations", "kept": f"{calcs.KEEP_DELETED_S // 86400} days, to restore them"},
            {"what": "Job runs", "kept": f"the last {jobs.KEEP_RUNS} of each job"},
            {"what": "Sign-in sessions", "kept": f"{auth.SESSION_TTL_SECONDS // 3600} hours at most"}]


def _number(version: str) -> tuple | None:
    m = re.fullmatch(r"v?(\d+(?:\.\d+)+)", version or "")
    return tuple(int(x) for x in m.group(1).split(".")) if m else None


def update_check() -> dict:
    """The newest release and the commit it is made from, from GitHub. Sends nothing about this server."""
    from baler.single.version import build_version

    req = urllib.request.Request(LATEST, headers={"Accept": "application/vnd.github+json", "User-Agent": "Baler"})
    try:
        with urllib.request.urlopen(req, timeout=10) as r:
            got = json.loads(r.read(1 << 20))
        tag = str(got["tag_name"])[:100]
    except (OSError, ValueError, KeyError, TypeError) as exc:
        return {"at": time.time(), "error": f"GitHub could not be asked: {exc}"}
    mine, new, commit = _number(build_version()), _number(tag), str(got.get("target_commitish") or "")
    return {"at": time.time(), "error": None, "latest": tag, "published": got.get("published_at"),
            "url": f"{RELEASES}/tag/{urllib.parse.quote(tag, safe='')}",
            "commit": commit if re.fullmatch(r"[0-9a-f]{40}", commit) else None,
            "newer": new > mine if mine and new else None}  # None: this build has no release number


def state(app) -> dict:
    from baler.single import backup
    from baler.single.version import build_version

    disk = shutil.disk_usage(app.data)
    mine = _number(build_version())
    return {"version": build_version(), "notes": f"{RELEASES}/tag/v{build_version().removeprefix('v')}" if mine else RELEASES,
            "update": getattr(app, "update_checked", None), "backup": backup.notes(app.data),
            "disk": {"total": disk.total, "free": disk.free, "data": _size(app.data), "low": disk.free < LOW_DISK * disk.total,
                     "path": str(app.data.resolve())},
            "services": services(app), "retention": retention()}


def register(app) -> None:
    from baler.single.app import require, send_json

    @app.route("GET", "/system")
    def read(h, app, path, query, body):
        if require(h, app, "admin"):
            send_json(h, 200, state(app))

    @app.route("POST", "/system/update-check")
    def check(h, app, path, query, body):
        if require(h, app, "admin"):
            app.update_checked = update_check()
            send_json(h, 200, app.update_checked)
