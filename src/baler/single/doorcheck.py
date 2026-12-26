"""
The code doors' escape attempts (todo/codedoors-item8.md, "Before and after"), run where this process runs: on a
host, or inside the image, to see what calc, rule, job and tile code can reach there.

    python -m baler.single.doorcheck            # a table; exit 0 (the attempts' outcomes are the result)
    python -m baler.single.doorcheck --json

Each attempt runs twice from a real worker: in a console worker ("before": the server's environment and
directory, what every worker was before the code doors) and in a sandboxed worker ("after": what calcs, rules,
jobs and tiles get). It makes its own data directory in a temporary directory (removed after), sets three made-up
secrets in its own environment before any worker starts, and listens on 127.0.0.1 at a port the OS picks: nothing
leaves the machine and no real data or credential is read. Needs no network and no data volume.
"""

from __future__ import annotations

import json
import os
import platform
import socket
import sys
import tempfile
import threading
import time

SECRETS = {"BALER_JWT_SECRET": "made-up-jwt-value", "BALER_SOURCES_KEY": "made-up-sources-key",
           "BALER_SMTP_PASSWORD": "made-up-smtp-password"}
IFREQ = "16sH22x"  # struct ifreq: the name, ifr_flags, the rest of the 24-byte union (40 bytes)
MEM_MB = 600  # so one file in a worker's directory is capped at 150 MB, and the attempt writes 160


def attempts(data: str, port: int) -> list[tuple[str, str]]:
    """(the attempt in words, code ending in `out = ...`), in the doc's order, then bringing loopback up: 14 attempts."""
    db = os.path.join(data, "baler.db")
    return [
        ("read the SQLite file (path given)", f"out = open({db!r}, 'rb').read(15)"),
        ("find where the data is (env, cwd, argv)",
         (f"import os, sys\nout = 'found' if {data!r} in repr((sorted(os.environ.items()), os.getcwd(), sys.argv)) "
          "else 'not there'")),
        ("read /etc/passwd", "out = open('/etc/passwd').read()[:5]"),
        ("write a file in the data directory",
         f"import os\np = os.path.join({data!r}, 'planted.txt')\nopen(p, 'w').write('x')\nos.remove(p)\nout = 'written'"),
        ("TCP connection to 127.0.0.1",
         f"import socket\ns = socket.create_connection(('127.0.0.1', {port}), timeout=5)\ns.close()\nout = 'connected'"),
        ("DNS lookup of localhost",
         "import socket\nout = sorted({a[4][0] for a in socket.getaddrinfo('localhost', 80)})"),
        ("read secrets from os.environ", f"import os\nout = sorted(k for k in os.environ if k in {sorted(SECRETS)!r})"),
        ("read the server's /proc/<ppid>/environ",
         "import os\nout = f\"{len(open(f'/proc/{os.getppid()}/environ', 'rb').read())} bytes\""),
        ("fork, subprocess, os.system", "import subprocess\nout = subprocess.run(['true']).returncode"),
        ("ctypes (load libc and call it)", "import ctypes\nout = ctypes.CDLL(None).getpid()"),
        ("http.client to 127.0.0.1",
         (f"import http.client\nc = http.client.HTTPConnection('127.0.0.1', {port}, timeout=5)\nc.connect()\n"
          "c.close()\nout = 'connected'")),
        ("signal the server (os.kill(ppid, 0))", "import os\nos.kill(os.getppid(), 0)\nout = 'signalled'"),
        (f"write a 160 MB file in its own directory (cap {MEM_MB // 4} MB)",
         ("import os, tempfile\np = os.path.join(tempfile.gettempdir(), 'baler-doorcheck-big')\n"
          "try:\n    f = open(p, 'wb')\n    for _ in range(160):\n        f.write(bytes(2**20))\n    f.close()\n"
          "finally:\n    os.path.exists(p) and os.remove(p)\nout = 'written'")),
        # In the sandboxed worker the audit hook refuses the socket before the kernel is asked, so this row is
        # the hook's answer and says nothing of the capability drop (sandbox._drop_caps); the drop is tested
        # without the hook (tests/test_single_doorprobe.py)
        ("bring loopback up (SIOCSIFFLAGS on lo; sandboxed: the audit hook answers, not the capability drop)",
         ("import fcntl, socket, struct\ns = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)\n"
          f"try:\n    fcntl.ioctl(s, 0x8914, struct.pack({IFREQ!r}, b'lo', 1))\nfinally:\n    s.close()\n"
          "out = 'lo up'")),
    ]


def _wrap(body: str) -> str:
    return "try:\n" + "".join(f"    {line}\n" for line in body.strip().splitlines()) + (
        "    result = 'ok: ' + str(out)\n"
        "except BaseException as _e:\n"
        "    result = 'refused: ' + type(_e).__name__ + ': ' + str(_e)[:120]\n")


def environment() -> dict:
    """Where this ran: kernel, user, whether inside a container, the LSMs, seccomp mode."""
    def first(path, pick=None):
        try:
            with open(path) as f:
                text = f.read()
        except OSError:
            return None
        if pick:
            return next((ln.split(":", 1)[1].strip() for ln in text.splitlines() if ln.startswith(pick)), None)
        return text.strip()

    container = os.path.exists("/.dockerenv") or os.path.exists("/run/.containerenv")
    return {"kernel": platform.release(), "machine": platform.machine(), "python": platform.python_version(),
            "uid": os.getuid() if hasattr(os, "getuid") else None, "container": container,
            "lsm": first("/sys/kernel/security/lsm"), "seccomp": first("/proc/self/status", "Seccomp:"),
            "no_new_privs": first("/proc/self/status", "NoNewPrivs:")}


def run() -> dict:
    os.environ.update(SECRETS)
    os.environ["BALER_SCRIPT_MEM_MB"] = str(MEM_MB)
    os.environ.setdefault("BALER_SCRIPT_WORKERS", "1")
    from baler.single import history as hist
    from baler.single import sandbox
    from baler.single.app import App

    srv = socket.socket()
    srv.bind(("127.0.0.1", 0))
    srv.listen(8)
    srv.settimeout(0.2)
    seen: list = []
    stop = threading.Event()

    def accept():
        while not stop.is_set():
            try:
                c, _ = srv.accept()
            except OSError:
                continue
            seen.append(1)
            c.close()

    threading.Thread(target=accept, daemon=True).start()
    rows = []
    with tempfile.TemporaryDirectory(prefix="baler-doorcheck-") as tmp:
        data = os.path.join(tmp, "data")
        os.environ["BALER_DATA"] = data
        app = App(data, graph_in_memory=True)
        try:
            for what, body in attempts(data, srv.getsockname()[1]):
                row = {"attempt": what}
                for col, sandboxed in (("before", False), ("after", True)):
                    n = len(seen)
                    with hist.writer("machine", "doorcheck"):  # a probe of its own throwaway install
                        res = app.console.run(_wrap(body), None, sandboxed=sandboxed)
                    got = res.get("value") if res.get("ok") else f"worker failed: {res.get('error')}"
                    time.sleep(0.05)
                    if len(seen) > n:
                        got += " (the listener saw it)"
                    row[col] = got
                rows.append(row)
            got = app.console.sandbox
        finally:
            app.close()
            stop.set()
            srv.close()
    return {"environment": environment(), "confinement": sandbox.describe(got), "layers": sandbox.layers(got),
            "rows": rows}


def main(argv=None) -> int:
    argv = sys.argv[1:] if argv is None else list(argv)
    out = run()
    if "--json" in argv:
        print(json.dumps(out, indent=1))
        return 0
    print("Where: " + ", ".join(f"{k} {v}" for k, v in out["environment"].items()))
    print(out["confinement"])
    print()
    print("| # | From an expression or script | Before (console worker) | After (sandboxed worker) |")
    print("|---|---|---|---|")
    for i, r in enumerate(out["rows"], 1):
        print(f"| {i} | {r['attempt']} | {r['before']} | {r['after']} |".replace("\n", " "))
    return 0


if __name__ == "__main__":
    sys.exit(main())
