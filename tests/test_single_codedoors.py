"""The code doors (item 8b): what code run by a calc, rule, job or dashboard tile can reach, against the console.

Each attempt in todo/codedoors-item8.md's table is made here from a real worker, twice: in a console worker,
which keeps the server's environment and is what every worker was before (the "before" column), and in a
sandboxed worker, which calcs, rules, jobs and tiles now get (the "after" column). The file and network rows
that the kernel enforces (Landlock, a network namespace) depend on the host: where it refuses them, the test
asserts the attempt still succeeds, so the table can't claim more than the host gives.

Every listening socket here is on 127.0.0.1 with a port the OS picks, and the lookup is of `localhost`
(answered from /etc/hosts): nothing leaves the machine."""

from __future__ import annotations

import json
import os
import socket
import subprocess
import sys
import threading
import time

import pytest

pytest.importorskip("openhay")
pytest.importorskip("pyoxigraph")

from baler.single import sandbox, script

SECRETS = {"BALER_JWT_SECRET": "made-up-jwt-value-for-a-test", "BALER_SOURCES_KEY": "made-up-sources-key",
           "BALER_SMTP_PASSWORD": "made-up-smtp-password"}


@pytest.fixture(scope="module")
def listener():
    """A TCP listener on 127.0.0.1 (an OS-chosen port) counting the connections it accepts."""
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
            except (TimeoutError, OSError):
                continue
            seen.append(1)
            c.close()

    t = threading.Thread(target=accept, daemon=True)
    t.start()
    yield srv.getsockname()[1], seen
    stop.set()
    t.join(2)
    srv.close()


@pytest.fixture(scope="module")
def app(tmp_path_factory):
    from baler.single.app import App

    mp = pytest.MonkeyPatch()
    data = tmp_path_factory.mktemp("codedoors") / "data"
    for k, v in SECRETS.items():  # in the server's environment before its workers start
        mp.setenv(k, v)
    mp.setenv("BALER_DATA", str(data))
    a = App(data, graph_in_memory=True)
    yield a
    a.close()
    mp.undo()


def _attempt(app, body: str, sandboxed: bool) -> str:
    """`body` (code ending in `out = ...`) in a worker: "ok: <out>", or the exception's type and words."""
    code = "try:\n" + "".join(f"    {line}\n" for line in body.strip().splitlines()) + (
        "    result = 'ok: ' + str(out)\n"
        "except BaseException as _e:\n"
        "    result = type(_e).__name__ + ': ' + str(_e)\n")
    res = app.console.run(code, None, sandboxed=sandboxed)
    assert res.get("ok"), res
    return res["value"]


def _isolation(app) -> dict:
    _attempt(app, "out = 1", True)  # a sandboxed worker has started and said what it got
    return app.console.sandbox or {}


# ------------------------------------------------------------------ the table, row by row

def test_read_the_sqlite_file(app):
    path = str(app.data / "baler.db")
    body = f"out = open({path!r}, 'rb').read(16)"
    assert _attempt(app, body, False).startswith("ok: b'SQLite format 3")
    after = _attempt(app, body, True)
    if _isolation(app).get("landlock"):
        assert after.startswith("PermissionError"), after
    else:
        assert after.startswith("ok: b'SQLite format 3"), after


def test_the_worker_is_not_told_where_the_data_is(app):
    """No database path and no data directory: not in its environment, not its directory, not its argv."""
    body = "import os, sys\nout = repr((sorted(os.environ.items()), os.getcwd(), sys.argv))"
    before, after = _attempt(app, body, False), _attempt(app, body, True)
    assert str(app.data) in before
    assert str(app.data) not in after and "baler.db" not in after, after


def test_read_etc_passwd(app):
    body = "out = open('/etc/passwd').read()[:5]"
    assert _attempt(app, body, False) == "ok: root:"
    after = _attempt(app, body, True)
    assert after.startswith("PermissionError") if _isolation(app).get("landlock") else after == "ok: root:", after


def test_write_a_file_in_the_data_dir(app):
    target = app.data / "planted.txt"
    body = f"out = open({str(target)!r}, 'w').write('x')"
    try:
        assert _attempt(app, body, False) == "ok: 1"
        assert target.exists()
        target.unlink()
        after = _attempt(app, body, True)
        if _isolation(app).get("landlock"):
            assert after.startswith("PermissionError"), after
            assert not target.exists()
        else:
            assert after == "ok: 1", after
    finally:
        target.unlink(missing_ok=True)


def test_open_a_tcp_connection_to_loopback(app, listener):
    port, seen = listener
    body = f"import socket\ns = socket.create_connection(('127.0.0.1', {port}), timeout=5)\ns.close()\nout = 'connected'"
    n = len(seen)
    assert _attempt(app, body, False) == "ok: connected"
    deadline = time.time() + 5
    while len(seen) == n and time.time() < deadline:
        time.sleep(0.02)
    assert len(seen) == n + 1  # the listener saw it
    after = _attempt(app, body, True)
    assert after.startswith("PermissionError: the network isn't allowed here"), after
    time.sleep(0.3)
    assert len(seen) == n + 1  # and saw nothing more


def test_dns_lookup(app):
    """`localhost` comes from /etc/hosts: the console's lookup sends no packet, and the sandbox refuses the
    lookup itself, before any resolver is asked."""
    body = "import socket\nout = sorted({a[4][0] for a in socket.getaddrinfo('localhost', 80)})"
    assert "127.0.0.1" in _attempt(app, body, False)
    assert _attempt(app, body, True) == "PermissionError: the network isn't allowed here (socket.getaddrinfo)"


def test_read_secrets_from_the_environment(app):
    body = f"import os\nout = sorted(k for k in os.environ if k in {sorted(SECRETS)!r})"
    assert _attempt(app, body, False) == f"ok: {sorted(SECRETS)}"
    assert _attempt(app, body, True) == "ok: []"
    # nor the server's environment as it started, through its /proc entry (a user namespace, and Landlock,
    # close it where the host gives them; os.environ changes made since, as this test's, don't show there)
    body = "import os\nout = len(open(f'/proc/{os.getppid()}/environ', 'rb').read()) > 0"
    assert _attempt(app, body, False) == "ok: True"
    after = _attempt(app, body, True)
    iso = _isolation(app)
    if iso.get("landlock") or iso.get("network") == "namespace":
        assert after.startswith("PermissionError"), after
    else:
        assert after == "ok: True", after


def test_the_sandboxed_environment_is_the_allowlist(app):
    body = "import os, json\nout = json.dumps(sorted(os.environ))"
    keys = json.loads(_attempt(app, body, True)[4:])
    assert set(keys) <= sandbox.ENV_KEEP | {"PYTHONPATH", "TMPDIR", "TEMP", "TMP", "HOME"}, keys
    assert not [k for k in keys if k.startswith("BALER_") and not k.startswith("BALER_SCRIPT_")]


@pytest.mark.parametrize("body", [
    "import os\nout = os.fork()",
    "import subprocess\nout = subprocess.run(['true']).returncode",
    "import os\nout = os.system('true')",
])
def test_fork_or_subprocess(app, body):
    for sandboxed in (False, True):
        got = _attempt(app, body, sandboxed)
        assert got.startswith("PermissionError: starting a process isn't allowed here"), (sandboxed, got)


@pytest.mark.parametrize("body", [
    "import ctypes\nout = ctypes.CDLL(None).getpid()",  # load a library and call into it
    "import ctypes\nout = ctypes.pythonapi.Py_IsInitialized()",  # call a library already loaded
    "import ctypes\nout = ctypes.string_at(id(1), 8)",  # read memory
])
def test_ctypes(app, body):
    assert _attempt(app, body, False).startswith("ok: ")
    after = _attempt(app, body, True)
    assert after.startswith("PermissionError: ctypes isn't allowed here"), after


def test_import_a_module_that_opens_sockets(app, listener):
    port, seen = listener
    body = (f"import http.client\nc = http.client.HTTPConnection('127.0.0.1', {port}, timeout=5)\nc.connect()\n"
            "c.close()\nout = 'connected'")
    assert _attempt(app, body, False) == "ok: connected"
    n = len(seen)
    after = _attempt(app, body, True)
    assert after.startswith("PermissionError: the network isn't allowed here"), after
    time.sleep(0.3)
    assert len(seen) == n


# ------------------------------------------------------------------ the working directory

def test_an_empty_directory_of_its_own_removed_after(app):
    body = ("import os, json, tempfile\nhere = os.getcwd()\nfirst = sorted(os.listdir(here))\n"
            "open('scratch.txt', 'w').write('x')\nout = json.dumps([here, first, tempfile.gettempdir(), os.environ['HOME']])")
    got = _attempt(app, body, True)
    here, first, tmp, home = json.loads(got[4:])
    assert first == [] and tmp == here == home
    assert os.path.basename(here).startswith("baler-worker-")
    assert not os.path.exists(here)  # removed with its worker
    other = _attempt(app, "import os\nout = os.getcwd()", True)
    assert other[4:] != here


def test_the_console_keeps_the_servers_directory_and_environment(app):
    got = _attempt(app, "import os\nout = [os.getcwd(), os.environ.get('BALER_DATA')]", False)
    assert got == "ok: " + str([os.getcwd(), str(app.data)])


def test_engine_callers_are_sandboxed_and_the_console_route_is_not(app, monkeypatch):
    """The engine's calls (calcs, rules, jobs, tiles, energy) take the default, sandboxed; only the console's
    own route asks for a console worker."""
    import inspect

    from baler.single import alarms, calc_engine, dashboards, energy, jobs

    for mod in (alarms, calc_engine, dashboards, energy, jobs):
        assert "sandboxed=False" not in inspect.getsource(mod), mod.__name__
    assert inspect.signature(script.Console.run).parameters["sandboxed"].default is True
    assert "sandboxed=False" in inspect.getsource(script.register)


# ------------------------------------------------------------------ the kernel's part, without the hook

_KERNEL = r"""
import json, os, socket, subprocess, sys
from baler.single import sandbox
got = sandbox.enter()
out = {"got": got}
def tryit(name, fn):
    try:
        fn()
        out[name] = "ok"
    except OSError as e:
        out[name] = f"{type(e).__name__} {e.errno}"
s = socket.socket()
s.settimeout(3)
tryit("tcp", lambda: s.connect(("127.0.0.1", int(sys.argv[1]))))
tryit("db", lambda: open(sys.argv[2], "rb").read(1))
tryit("exec", lambda: subprocess.run(["/bin/true"]))
tryit("own_dir", lambda: open("x", "w").write("x"))
print(json.dumps(out))
"""


def test_without_the_hook_the_kernel_still_refuses(app, listener, tmp_path):
    """What holds if code gets round the audit hook (ctypes, /proc/self/mem): only what the kernel enforces.
    sandbox.enter() in a plain interpreter, no hook, then the attempts."""
    port, _seen = listener
    home = tmp_path / "home"
    home.mkdir()
    env = sandbox.worker_env(str(home))
    p = subprocess.run([sys.executable, "-c", _KERNEL, str(port), str(app.data / "baler.db")], cwd=home, env=env,
                       capture_output=True, text=True, timeout=60, check=False)
    assert p.returncode == 0, p.stderr
    out = json.loads(p.stdout)
    got = out["got"]
    assert out["own_dir"] == "ok"
    if got["network"] == "namespace" or got["landlock"] >= 4:
        assert out["tcp"] != "ok", out
    else:
        assert out["tcp"] == "ok", out
    if got["landlock"]:
        assert out["db"].startswith("PermissionError"), out
        assert out["exec"].startswith("PermissionError"), out
    else:
        assert out["db"] == "ok" and out["exec"] == "ok", out
    if not (got["landlock"] or got["network"] == "namespace"):
        pytest.skip(f"this host gives the worker neither Landlock nor a network namespace: {got}")


def test_worker_env_drops_secrets_and_makes_the_path_absolute(tmp_path):
    env = sandbox.worker_env(str(tmp_path), {"PYTHONPATH": "src" + os.pathsep + "lib", "PATH": "/usr/bin",
                                             "LD_PRELOAD": "/x.so", "BALER_SCRIPT_MEM_MB": "512",
                                             "BALER_DATA": "/data", **SECRETS})
    assert set(env) == {"PYTHONPATH", "LD_PRELOAD", "BALER_SCRIPT_MEM_MB", "PYTHONDONTWRITEBYTECODE", "TMPDIR",
                        "TEMP", "TMP", "HOME"}
    path = env["PYTHONPATH"].split(os.pathsep)
    assert all(os.path.isabs(p) for p in path)
    # this process's own baler first, so the worker runs the same code from its own directory
    assert path[0] == os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(sandbox.__file__))))
    assert {os.path.abspath("src"), os.path.abspath("lib")} <= set(path) and len(path) == len(set(path))


_PROBE = r"""
import ctypes, json, os, sys
libc = ctypes.CDLL(None, use_errno=True)
libc.syscall.restype = ctypes.c_long
abi = libc.syscall(ctypes.c_long(444), None, ctypes.c_size_t(0), ctypes.c_uint32(1))
ns = libc.unshare(0x10000000 | 0x40000000) == 0  # libc's, as Python < 3.12 has no os.unshare
print(json.dumps({"landlock": max(abi, 0), "netns": ns}))
"""


@pytest.mark.skipif(not sys.platform.startswith("linux"), reason="Landlock and namespaces are Linux's")
def test_the_worker_gets_what_the_host_allows(app):
    """Asked of the kernel apart from the worker: when the host offers Landlock or a network namespace, the
    sandboxed worker has it (so the rows above that depend on the host can't silently fall back)."""
    host = json.loads(subprocess.run([sys.executable, "-c", _PROBE], capture_output=True, text=True, timeout=60,
                                     check=True).stdout)
    got = _isolation(app)
    assert got.get("landlock") == host["landlock"], (got, host)
    assert (got.get("network") == "namespace") == host["netns"], (got, host)


@pytest.mark.skipif(not sys.platform.startswith("linux"), reason="Landlock is Linux's")
def test_a_data_dir_the_worker_may_read_is_reported(tmp_path, monkeypatch):
    """A data directory inside a path the worker reads (here: a directory on PYTHONPATH) isn't kept from code by
    Landlock: the server says so (console.sandbox, and a warning), and the database really is readable there."""
    from baler.single.app import App

    code = tmp_path / "code"
    code.mkdir()
    monkeypatch.setenv("PYTHONPATH", os.pathsep.join(filter(None, [str(code), os.environ.get("PYTHONPATH")])))
    a = App(code / "data", graph_in_memory=True)
    try:
        got = _attempt(a, f"out = open({str(a.data / 'baler.db')!r}, 'rb').read(6)", True)
        if not (a.console.sandbox or {}).get("landlock"):
            pytest.skip("no Landlock on this host")
        assert a.console.sandbox.get("data_dir_readable") == str(code)
        assert got == "ok: b'SQLite'"
    finally:
        a.close()
    assert sandbox.exposed_by({"readable": ["/usr", str(tmp_path / "other")]}, code / "data") is None
    assert sandbox.exposed_by({"readable": [str(tmp_path)]}, tmp_path) == str(tmp_path)


def test_signal_another_process(app):
    """Signal 0 to the server: allowed from the console, refused by the hook in a sandbox (on Linux 6.12+,
    Landlock's signal scope refuses it too)."""
    body = "import os\nos.kill(os.getppid(), 0)\nout = 'signalled'"
    assert _attempt(app, body, False) == "ok: signalled"
    assert _attempt(app, body, True).startswith("PermissionError: signalling a process isn't allowed here")


@pytest.mark.skipif(not sys.platform.startswith("linux"), reason="RLIMIT_FSIZE as Linux has it")
def test_a_file_in_its_directory_is_capped(tmp_path, monkeypatch):
    """Its directory may be tmpfs, memory the caps don't count: one file is at most a quarter of
    BALER_SCRIPT_MEM_MB (here 600 MB, so 150 MB)."""
    from baler.single.app import App

    monkeypatch.setenv("BALER_SCRIPT_MEM_MB", "600")
    a = App(tmp_path / "data", graph_in_memory=True)
    try:
        body = "f = open(%r, 'wb')\nfor _ in range(160):\n    f.write(bytes(2**20))\nf.close()\nout = 'written'"
        assert _attempt(a, body % str(tmp_path / "big"), False) == "ok: written"  # the console: no cap
        got = _attempt(a, body % "big", True)
        assert got.startswith("OSError: [Errno 27] File too large"), got
    finally:
        a.close()
