"""Soak check: a Baler server's script workers and open files stay bounded.

Samples the server's baler.single.runner children (by host PID, or a container's PID 1) every few seconds and
fails if any sample holds more than the bound:

    BOUND = BALER_SCRIPT_WORKERS (warm, default 2) + BALER_SCRIPT_CONCURRENCY (running, default min(4, cores))

A run takes a worker (from the warm pool, or a new one when the pool is empty) and kills it when it ends; the
pool refills to its size; at most CONCURRENCY run at once. So at any moment: at most WARM + CONCURRENCY. Zombies
are reported: a server's own worker is reaped when it is killed (Worker.kill waits for it); a zombie that stays
is an orphan handed to the server as a container's PID 1 (run the container with --init to reap those).

Open files, by kind (sqlite, rocksdb, socket, pipe, other), against FD_BOUND (default 256, --fd-bound):
RocksDB keeps ~15; SQLite 3 a connection (db, -wal, -shm), at most 16 idle plus those in use; a worker 2
pipes; sockets for the listener, the broker and clients. Measured on a rig copy of the demo (Dec 23):
33 at start, 47-64 through 200 console runs, 70 calc saves and staged versions, 200 Haystack reads, 50
connector polls and 20 MQTT device connects, 51 after. The process's open-file limit is printed: the demo
container's soft limit is 1024, and paho's own select() loop stopped at descriptor 1024 before the node's
clients moved to selectors.

    python scripts/soak/runner_bound.py (--pid N | --container NAME) [--samples 60] [--every 5] [--bound N]
        [--fd-bound N]

Exit 0 within both bounds, 1 over either. Prints one JSON line per sample and a summary.
"""
from __future__ import annotations

import argparse
import ast
import json
import os
import subprocess
import sys
import time


def _children(ppid: int) -> list[tuple[int, str, str, int]]:
    out = []
    for d in os.listdir("/proc"):
        if not d.isdigit():
            continue
        try:
            with open(f"/proc/{d}/stat") as f:
                rest = f.read().rsplit(") ", 1)[1].split()
            if int(rest[1]) != ppid:
                continue
            with open(f"/proc/{d}/cmdline", "rb") as f:
                cmd = f.read().replace(b"\0", b" ").decode(errors="replace")
            rss = 0
            with open(f"/proc/{d}/status") as f:
                for line in f:
                    if line.startswith("VmRSS:"):
                        rss = int(line.split()[1])
        except OSError:
            continue
        out.append((int(d), rest[0], cmd, rss))
    return out


_KINDS = """
import collections, os, sys
c = collections.Counter()
p = sys.argv[1]
if p == "serve":  # in a container: the server, PID 1 or the child of an init (docker run --init)
    for d in sorted(x for x in os.listdir("/proc") if x.isdigit()):
        try:
            cmd = open(f"/proc/{d}/cmdline", "rb").read()
            if b"baler.single" in cmd and b"runner" not in cmd and b"init" not in cmd.split(b"\\0")[0]:
                p = d
                break
        except OSError:
            pass
for fd in os.listdir(f"/proc/{p}/fd"):
    try:
        t = os.readlink(f"/proc/{p}/fd/{fd}")
    except OSError:
        continue
    k = t.split(":")[0] if t.startswith(("socket:", "pipe:", "anon_inode:")) else (
        "rocksdb" if "/graph" in t else "sqlite" if ".db" in t else "other")
    c[k] += 1
lim = open(f"/proc/{p}/limits").read().split("Max open files")[1].split()[:2]
print(dict(c), lim[0], lim[1])
"""


def open_files(pid: int, container: str | None) -> tuple[dict, str]:
    """Open files of `pid` by kind, and its open-file limit (soft/hard). In a container the server
    runs as another user: read through `docker exec` as PID 1 there."""
    if container:
        out = subprocess.run(["docker", "exec", container, "python", "-c", _KINDS, "serve"], capture_output=True,
                             text=True, check=True).stdout
    else:
        out = subprocess.run([sys.executable, "-c", _KINDS, str(pid)], capture_output=True, text=True,
                             check=True).stdout
    kinds, soft, hard = out.rsplit(" ", 2)
    kinds = ast.literal_eval(kinds)
    return {"total": sum(kinds.values()), **dict(sorted(kinds.items()))}, f"{soft}/{hard.strip()}"


def sample(pid: int, container: str | None = None) -> dict:
    ch = _children(pid)
    run = [c for c in ch if "baler.single.runner" in c[2] and c[1] != "Z"]
    files, _ = open_files(pid, container)
    return {"t": time.strftime("%H:%M:%S", time.gmtime()), "runners": len(run),
            "runner_rss_mb": round(sum(c[3] for c in run) / 1024, 1), "zombies": sorted(c[0] for c in ch if c[1] == "Z"),
            "files": files}


def main(argv=None) -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--pid", type=int)
    ap.add_argument("--container")
    ap.add_argument("--samples", type=int, default=60)
    ap.add_argument("--every", type=float, default=5)
    ap.add_argument("--bound", type=int)
    ap.add_argument("--fd-bound", type=int, default=256)
    a = ap.parse_args(argv)
    pid = a.pid
    if a.container:
        pid = int(subprocess.run(["docker", "inspect", "-f", "{{.State.Pid}}", a.container], capture_output=True,
                                 text=True, check=True).stdout.strip())
    if not pid:
        ap.error("--pid or --container")
    if a.container:  # with --init, PID 1 is the init and the server its child
        server = [c for c in _children(pid) if "baler.single" in c[2] and "runner" not in c[2]]
        if server:
            pid = server[0][0]
    bound = a.bound or (int(os.environ.get("BALER_SCRIPT_WORKERS", "2"))
                        + int(os.environ.get("BALER_SCRIPT_CONCURRENCY") or min(4, os.cpu_count() or 1)))
    _, limit = open_files(pid, a.container)
    most, most_files, seen_z, always_z = 0, 0, set(), None
    for i in range(a.samples):
        s = sample(pid, a.container)
        print(json.dumps(s), flush=True)
        most = max(most, s["runners"])
        most_files = max(most_files, s["files"]["total"])
        seen_z |= set(s["zombies"])
        always_z = set(s["zombies"]) if always_z is None else always_z & set(s["zombies"])
        if i + 1 < a.samples:
            time.sleep(a.every)
    ok = most <= bound and most_files <= a.fd_bound
    print(json.dumps({"bound": bound, "most_runners": most, "fd_bound": a.fd_bound, "most_open_files": most_files,
                      "open_file_limit": limit, "ok": ok, "zombies_seen": len(seen_z),
                      "zombies_that_stayed": sorted(always_z or [])}))
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
