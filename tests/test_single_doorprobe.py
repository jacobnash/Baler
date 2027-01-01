"""Code confinement, reported and enforced (todo/codedoors-item8.md, "Probe and policy").

The sandboxed worker probes each layer as it starts (namespace, Landlock and its ABI, environment scrub, private
temp dir, audit hook); the node says which are active, in plain words, on /health and in its log. The setting
code_confinement says what to do when one is missing: "warn" (run, and log it) or "refuse" (code non-admins start
is refused, saying which layers are missing; admins still run).

A missing layer is simulated by the tests, never by editing the code: the probe's syscall wrappers are replaced
in this process (os.unshare, sandbox._libc), or the server is told by a replaced Worker.ready that its worker
had no namespace."""

from __future__ import annotations

import errno
import json
import subprocess
import sys
import threading

import pytest

pytest.importorskip("openhay")
pytest.importorskip("pyoxigraph")
requests = pytest.importorskip("requests")

from baler.single import sandbox, script, site_settings

PASSWORD = "correct-horse-9"
EMAIL = {"operator": "op@example.com", "viewer": "viewer@example.com"}
NO_NS = "refused (unshare: EPERM, Operation not permitted)"


def _serve(app):
    from baler.single.app import make_server

    srv = make_server(app, "127.0.0.1", 0)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    return srv, f"http://127.0.0.1:{srv.server_address[1]}"


def _login(base, email):
    tok = requests.post(base + "/auth/login", json={"email": email, "password": PASSWORD}, timeout=30).json()["token"]
    return {"Authorization": f"Bearer {tok}"}


def _without_namespace(monkeypatch):
    """The server hears from each sandboxed worker that it got no namespace (whatever the host gave it)."""
    real = script.Worker.ready

    def ready(self, timeout=60):
        real(self, timeout)
        if self.sandbox is not None:
            self.sandbox = {**self.sandbox, "network": NO_NS}

    monkeypatch.setattr(script.Worker, "ready", ready)


@pytest.fixture
def node(tmp_path, monkeypatch):
    """An app whose workers report no namespace, served on 127.0.0.1, with an admin, an operator and a viewer,
    the calc tests' records and one computed calc (its id: app.offset_calc)."""
    import openhay as oh
    import test_single_calcs_params as P

    from baler.haystack_import import import_records
    from baler.single.app import App

    _without_namespace(monkeypatch)
    app = App(tmp_path / "data", graph_in_memory=True)
    import_records(app.store, [oh.from_hayson(r) for r in P.RECS], "site")
    for email, role in (("admin@example.com", "admin"), ("op@example.com", "operator"),
                        ("viewer@example.com", "viewer")):
        app.accounts.create_user(email, PASSWORD, role)
    app.offset_calc = P.offset(app)  # computed by the engine (no request): runs in warn and refuse alike
    srv, base = _serve(app)
    assert app.console.probed.wait(60)
    yield app, base
    srv.shutdown()
    app.close()


# ------------------------------------------------------------------ the probe

_HOST = r"""
import ctypes, json
libc = ctypes.CDLL(None, use_errno=True)
libc.syscall.restype = ctypes.c_long
abi = libc.syscall(ctypes.c_long(444), None, ctypes.c_size_t(0), ctypes.c_uint32(1))
ns = libc.unshare(0x10000000 | 0x40000000) == 0
print(json.dumps({"landlock": max(abi, 0), "netns": ns}))
"""


@pytest.mark.skipif(not sys.platform.startswith("linux"), reason="Landlock and namespaces are Linux's")
def test_every_layer_is_probed_and_reported(tmp_path, capfd):
    """On this host, as it is: every layer is reported, active or not, agreeing with the kernel asked apart from
    the worker, and the line goes to the log."""
    from baler.single.app import App

    app = App(tmp_path / "data", graph_in_memory=True)
    try:
        assert app.console.probed.wait(60)
        cc = app.console.confinement()
    finally:
        app.close()
    host = json.loads(subprocess.run([sys.executable, "-c", _HOST], capture_output=True, text=True, timeout=60,
                                     check=True).stdout)
    assert set(cc["layers"]) == {"namespace", "landlock", "env", "tempdir", "hook"}
    assert cc["layers"]["namespace"]["active"] == host["netns"], (cc, host)
    assert cc["layers"]["landlock"]["active"] == bool(host["landlock"]), (cc, host)
    if host["landlock"]:
        assert f"Landlock active (ABI {host['landlock']}" in cc["summary"]
    for key in ("env", "tempdir", "hook"):  # the worker's own: always there on this host
        assert cc["layers"][key] == {"active": True, "detail": "ok"}, cc
    for name in ("namespace", "Landlock", "environment scrub", "private temp dir", "audit hook"):
        assert name in cc["summary"]
    assert cc["summary"].startswith("Code confinement: ")
    assert cc["policy"] == "warn"
    assert cc["summary"] in capfd.readouterr().err  # in the log, once a worker reported


_ENTER = r"""
import ctypes, errno, fcntl, json, os, socket, struct, tempfile
os.chdir(tempfile.mkdtemp(prefix="baler-worker-"))
from baler.single import sandbox
got = sandbox.enter()
status = {k: int(v, 16) for k, _, v in (ln.partition(":\t") for ln in open("/proc/self/status").read().splitlines())
          if k in ("CapEff", "CapPrm", "CapBnd", "CapAmb")}
lo = "no namespace"
if got["network"] == "namespace":
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)  # no audit guard here: the kernel alone answers
    try:
        fcntl.ioctl(s, 0x8914, struct.pack("16sH22x", b"lo", 1))  # SIOCSIFFLAGS, IFF_UP (struct ifreq: 40 bytes)
        lo = "up"
    except OSError as e:
        lo = errno.errorcode.get(e.errno, str(e.errno))
    finally:
        s.close()
print(json.dumps({"got": {k: got[k] for k in ("network", "caps") if k in got}, "status": status, "lo": lo,
                  "layer": sandbox.layers(got)["namespace"]}))
"""


@pytest.mark.skipif(not sys.platform.startswith("linux"), reason="capabilities and namespaces are Linux's")
def test_the_worker_keeps_no_capability_in_its_namespace():
    """enter() in a fresh process, as a sandboxed worker: right after unshare it drops every capability, so code
    can't bring loopback up or reach netfilter as CAP_NET_ADMIN of its own namespace."""
    import os

    env = {**os.environ, "PYTHONPATH": os.pathsep.join(p for p in sys.path if p)}
    out = json.loads(subprocess.run([sys.executable, "-c", _ENTER], capture_output=True, text=True, timeout=60,
                                    check=True, env=env).stdout)
    assert out["status"]["CapEff"] == 0 and out["status"]["CapPrm"] == 0, out
    if out["got"]["network"] == "namespace":
        assert out["got"]["caps"].startswith("dropped"), out
        assert out["status"]["CapAmb"] == 0, out
        if out["got"]["caps"] == "dropped":  # not where AppArmor refuses PR_CAPBSET_DROP (Ubuntu's userns rule)
            assert out["status"]["CapBnd"] == 0, out
        assert out["lo"] == "EPERM", out
        kept = out["got"]["caps"][len("dropped"):]
        assert out["layer"] == {"active": True, "detail": "network namespace, no network, no capabilities" + kept}, out


_NNP = r"""
import json, os, tempfile
os.chdir(tempfile.mkdtemp(prefix="baler-worker-"))
from baler.single import sandbox
def no_landlock(*a):
    raise OSError(38, "landlock_create_ruleset: ENOSYS")  # a kernel without Landlock
sandbox._landlock = no_landlock
got = sandbox.enter()
nnp = next(ln.split()[1] for ln in open("/proc/self/status") if ln.startswith("NoNewPrivs:"))
print(json.dumps({"landlock": got["landlock"], "no_new_privs": got.get("no_new_privs"), "status": nnp}))
"""


@pytest.mark.skipif(not sys.platform.startswith("linux"), reason="no_new_privs is Linux's")
def test_no_new_privs_holds_without_landlock():
    """enter() sets no_new_privs itself: on a kernel without Landlock (which set it before) it still holds."""
    import os

    env = {**os.environ, "PYTHONPATH": os.pathsep.join(p for p in sys.path if p)}
    out = json.loads(subprocess.run([sys.executable, "-c", _NNP], capture_output=True, text=True, timeout=60,
                                    check=True, env=env).stdout)
    assert out["landlock"] == 0, out
    assert out["status"] == "1" and out["no_new_privs"] == "set", out


def test_a_kept_bounding_set_is_in_the_namespace_detail():
    got = {"network": "namespace", "caps": "dropped (bounding set kept: PR_CAPBSET_DROP 0: EPERM, Operation not "
                                           "permitted)", "landlock": 4, "env": "ok", "tempdir": "ok", "hook": "ok"}
    assert sandbox.layers(got)["namespace"] == {
        "active": True, "detail": "network namespace, no network, no capabilities (bounding set kept: "
                                  "PR_CAPBSET_DROP 0: EPERM, Operation not permitted)"}
    assert sandbox.layers({**got, "caps": "dropped"})["namespace"]["detail"] == (
        "network namespace, no network, no capabilities")


def test_doorchecks_loopback_row_is_a_40_byte_ifreq_and_says_the_hook_answers():
    import struct

    from baler.single import doorcheck

    assert struct.calcsize(doorcheck.IFREQ) == 40  # sizeof(struct ifreq) on Linux, 32- and 64-bit
    what, code = doorcheck.attempts("/nowhere", 1)[-1]
    assert "SIOCSIFFLAGS" in what and "audit hook answers, not the capability drop" in what
    assert f"struct.pack({doorcheck.IFREQ!r}, b'lo', 1)" in code


def test_a_namespace_that_keeps_its_capabilities_is_missing():
    """Fails closed: under refuse, a worker whose capabilities couldn't be dropped doesn't count as namespaced."""
    full = {"network": "namespace", "landlock": 4, "env": "ok", "tempdir": "ok", "hook": "ok"}
    assert sandbox.missing({**full, "caps": "dropped"}) == []
    kept = {**full, "caps": "kept (capset: EPERM, Operation not permitted)"}
    assert sandbox.layers(kept)["namespace"] == {
        "active": False, "detail": "namespace, but capabilities kept (capset: EPERM, Operation not permitted)"}
    assert sandbox.missing(kept) == ["namespace"]
    assert sandbox.missing(full) == ["namespace"]  # not reported dropped: not assumed


@pytest.mark.skipif(not sys.platform.startswith("linux"), reason="capabilities are Linux's")
def test_capabilities_that_cant_be_dropped_are_reported(monkeypatch):
    """A refused capset is an error enter() reports, not a silent pass (a refused bounding-set drop alone
    isn't: capset still empties what the process holds)."""
    import ctypes

    class Refusing:
        def prctl(self, *a):
            return 0

        def capset(self, *a):
            ctypes.set_errno(errno.EPERM)
            return -1

    monkeypatch.setattr(sandbox, "_libc", lambda: (ctypes, Refusing()))
    with pytest.raises(OSError, match="capset: EPERM"):
        sandbox._drop_caps()
    monkeypatch.setattr(sandbox, "_netns", lambda: "namespace")
    monkeypatch.setattr(sandbox, "_landlock", lambda *a: 0)
    got = sandbox.enter()
    assert got["caps"].startswith("kept (capset: EPERM"), got
    assert not sandbox.layers(got)["namespace"]["active"]


def test_a_refused_namespace_is_reported_with_its_reason(monkeypatch):
    def refuse(flags):
        raise OSError(errno.EPERM, "Operation not permitted")

    monkeypatch.setattr(sandbox.os, "unshare", refuse, raising=False)
    got = sandbox._netns()
    assert got == "refused (unshare: EPERM, Operation not permitted)"
    line = sandbox.describe({"network": got, "landlock": 4, "env": "ok", "tempdir": "ok", "hook": "ok"})
    assert line == ("Code confinement: namespace unavailable (refused (unshare: EPERM, Operation not permitted)); "
                    "Landlock active (ABI 4); environment scrub active; private temp dir active; audit hook active")


class _RefusingLibc:
    """A libc whose syscalls are all refused (as a seccomp profile refuses Landlock's): -1, errno EPERM."""

    def __init__(self, ctypes):
        self.syscall = lambda *a: -1
        self.unshare = lambda *a: -1
        ctypes.set_errno(errno.EPERM)


@pytest.mark.skipif(not sys.platform.startswith("linux"), reason="Landlock is Linux's")
def test_landlock_refused_is_reported_with_its_reason_not_silently(monkeypatch, tmp_path):
    """Before, a refused landlock_create_ruleset left `landlock: 0` with no reason at all (silently)."""
    import ctypes

    monkeypatch.setattr(sandbox, "_libc", lambda: (ctypes, _RefusingLibc(ctypes)))
    monkeypatch.setattr(sandbox.os, "unshare", lambda flags: (_ for _ in ()).throw(OSError(errno.EPERM, "no")),
                        raising=False)
    monkeypatch.chdir(tmp_path)
    got = sandbox.enter()
    assert got["landlock"] == 0
    assert got["landlock_error"] == "landlock_create_ruleset: EPERM, Operation not permitted", got
    ls = sandbox.layers(got)
    assert ls["landlock"] == {"active": False, "detail": "landlock_create_ruleset: EPERM, Operation not permitted"}
    assert "Landlock unavailable (landlock_create_ruleset: EPERM, Operation not permitted)" in sandbox.describe(got)
    assert set(sandbox.missing(got)) >= {"namespace", "Landlock"}


def test_env_tempdir_and_hook_probes_say_what_is_wrong(monkeypatch, tmp_path):
    (tmp_path / "x").write_text("x")
    got = sandbox.probe(environ={"HOME": str(tmp_path), "TMPDIR": "/tmp", "BALER_DATA": "/data",
                                 "BALER_JWT_SECRET": "made-up"}, cwd=str(tmp_path))
    assert got["env"] == "unexpected variables: BALER_DATA, BALER_JWT_SECRET"
    assert "not a baler-worker-* directory" in got["tempdir"] and "TMPDIR isn't its directory" in got["tempdir"]
    assert got["hook"] == "ok"
    home = tmp_path / "baler-worker-abc"
    home.mkdir(mode=0o700)
    ok = sandbox.probe(environ={"HOME": str(home), "TMPDIR": str(home), "LANG": "C.UTF-8"}, cwd=str(home))
    assert ok == {"env": "ok", "tempdir": "ok", "hook": "ok"}

    # audit hooks that don't fire, or can't be added
    monkeypatch.setattr(sandbox, "_HOOKED", [sandbox._probe_hook])
    monkeypatch.setattr(sandbox.sys, "audit", lambda *a: None)
    assert sandbox.probe(environ={}, cwd=str(home))["hook"] == "an audit hook was added but didn't fire"
    monkeypatch.setattr(sandbox, "_HOOKED", [])
    monkeypatch.setattr(sandbox.sys, "addaudithook", lambda h: (_ for _ in ()).throw(RuntimeError("refused")))
    got = sandbox.probe(environ={}, cwd=str(home))
    assert got["hook"] == "failed (RuntimeError: refused)"
    assert "audit hook unavailable (failed (RuntimeError: refused))" in sandbox.describe(
        {"network": "namespace", "landlock": 4, **got})


def test_layers_not_reported_are_missing_not_assumed():
    assert sandbox.missing(None) == ["namespace", "Landlock", "environment scrub", "private temp dir", "audit hook"]
    assert sandbox.describe(None).startswith("Code confinement: not probed yet")
    old = {"network": "namespace", "caps": "dropped", "landlock": 4}  # a worker that predates the probe
    assert sandbox.missing(old) == ["environment scrub", "private temp dir", "audit hook"]


def test_a_readable_data_dir_is_landlock_incomplete_not_active():
    got = {"network": "namespace", "caps": "dropped", "landlock": 4, "env": "ok", "tempdir": "ok", "hook": "ok",
           "data_dir_readable": "/srv/code"}
    assert sandbox.layers(got)["landlock"] == {
        "active": False, "detail": "ABI 4, but the data directory is under /srv/code, which workers may read"}
    assert sandbox.missing(got) == ["Landlock"]
    assert "Landlock incomplete (ABI 4, but the data directory is under /srv/code" in sandbox.describe(got)


# ------------------------------------------------------------------ /health, and the admins' detail

def test_health_says_only_complete_or_incomplete_and_admins_get_the_detail(node, monkeypatch):
    app, base = node
    r = requests.get(base + "/health", timeout=30)  # public, as before
    assert r.json()["codeConfinement"] == "incomplete"
    for word in ("namespace", "EPERM", "policy", "refuse", "warn", "baler-worker", "Landlock"):
        assert word not in r.text, word
    assert requests.get(base + "/script/confinement", timeout=30).status_code == 401
    assert requests.get(base + "/script/confinement", headers=_login(base, "op@example.com"),
                        timeout=30).status_code == 403
    cc = requests.get(base + "/script/confinement", headers=_login(base, "admin@example.com"), timeout=30).json()
    assert cc["policy"] == "warn" and cc["missing"] == ["namespace"]
    assert cc["layers"]["namespace"] == {"active": False, "detail": NO_NS}
    assert cc["summary"].startswith(f"Code confinement: namespace unavailable ({NO_NS}); Landlock ")
    assert set(cc["layers"]) == {"namespace", "landlock", "env", "tempdir", "hook"}

    # nothing it reads can make liveness a 500
    class Broken:
        @property
        def sandbox(self):
            raise RuntimeError("no store")

    with monkeypatch.context() as m:  # undone before the app closes
        m.setattr(app, "console", Broken())
        r = requests.get(base + "/health", timeout=30)
    assert r.status_code == 200 and r.json()["codeConfinement"] == "unknown"


# ------------------------------------------------------------------ the setting

def _job(base, h):
    return requests.post(base + "/jobs", headers=h, timeout=60,
                         json={"name": "j", "schedule": "every 1day", "code": "result = 1"})


def _dashboard(base, admin):
    r = requests.post(base + "/script/functions", headers=admin, timeout=60,
                      json={"name": "answer", "code": "def answer(sites=None, equips=None, range=None):\n    return 42\n"})
    assert r.status_code == 200, r.text
    r = requests.post(base + "/dashboards", headers=admin, timeout=60, json={"name": "d", "tiles": [
        {"type": "function", "fn": "answer"}, {"type": "table", "title": "AHUs", "filter": "ahu", "columns": ["dis"]}]})
    assert r.status_code == 200, r.text
    return r.json()["id"]


def _explain(base, app, h):
    import test_single_calcs_params as P

    return requests.get(base + f"/calcs/{app.offset_calc}/explain", headers=h, timeout=120, params={
        "target": "s1.ahu1", "at": P.ms(2)})


def _refuse(base, admin):
    r = requests.patch(base + "/settings", headers=admin, json={"code_confinement": "refuse"}, timeout=30)
    assert r.status_code == 200, r.text


def test_refuse_blocks_every_run_a_non_admin_starts_and_not_an_admin(node):
    """Every sandboxed run execs each saved function's top level, so every run a non-admin's request starts is
    their code run: the kpi peak, a calc's explain, every dashboard tile that runs in a worker."""
    app, base = node
    admin, op, viewer = (_login(base, e) for e in ("admin@example.com", "op@example.com", "viewer@example.com"))
    did = _dashboard(base, admin)
    _refuse(base, admin)

    for h in (op, viewer):
        tiles = requests.get(base + f"/dashboards/{did}/data", headers=h, timeout=60).json()["tiles"]
        for t in tiles:
            assert t["data"]["kind"] == "error" and "missing namespace" in t["data"]["error"], t
    r = _job(base, op)
    assert r.status_code == 403 and "missing namespace" in r.json()["error"], r.text

    # an admin still runs, the same routes
    assert "missing namespace" not in requests.get(base + "/kpis/peak", headers=admin, timeout=120).text
    r = _explain(base, app, admin)
    assert r.status_code == 200 and "missing namespace" not in r.text, r.text
    tiles = requests.get(base + f"/dashboards/{did}/data", headers=admin, timeout=60).json()["tiles"]
    assert "42" in json.dumps(tiles[0]["data"]) and tiles[1]["data"]["kind"] == "table", tiles
    assert _job(base, admin).status_code == 200
    # and the engine's own runs (no request) too
    assert app.console.run("result = 1", None)["ok"]

    # every layer active: refuse refuses nothing
    app.console.sandbox = {**app.console.sandbox, "network": "namespace", "caps": "dropped"}
    assert app.console.refusal({"role": "operator"}) is None

    r = requests.patch(base + "/settings", headers=admin, json={"code_confinement": "maybe"}, timeout=30)
    assert r.status_code == 400 and "warn or refuse" in r.json()["error"]


@pytest.mark.parametrize("role", ["operator", "viewer"])
def test_refuse_covers_the_kpi_peak(node, role):
    """GET /kpis/peak runs the energy program in a worker (energy.coincident), as no caller in particular."""
    _app, base = node
    _refuse(base, _login(base, "admin@example.com"))
    r = requests.get(base + "/kpis/peak", headers=_login(base, EMAIL[role]), timeout=120)
    assert r.status_code == 403 and r.json()["error"].startswith("refused: code confinement is missing namespace"), r.text


@pytest.mark.parametrize("role", ["operator", "viewer"])
def test_refuse_covers_a_calcs_explain(node, role):
    """GET /calcs/<id>/explain (any role) recomputes the sample in a worker (calc_engine.compute_many)."""
    app, base = node
    _refuse(base, _login(base, "admin@example.com"))
    r = _explain(base, app, _login(base, EMAIL[role]))
    assert "missing namespace" in r.text, r.text


def test_a_run_is_judged_by_the_worker_that_takes_it(node):
    """The newest worker's report isn't what decides: the one handed the job is."""
    app, base = node
    _refuse(base, _login(base, "admin@example.com"))
    # the latest report: all there. Held against the warm pool's refill, whose worker still starting would otherwise
    # report after this and be the latest (#628: it failed so once in CI)
    with app.console._fill:
        app.console.sandbox = {**app.console.sandbox, "network": "namespace", "caps": "dropped"}
        assert app.console.refusal({"role": "operator"}) is None
    token = script.STARTED_BY.set({"role": "operator"})
    try:
        res = app.console.run("result = 1", None)  # this worker (Worker.ready, replaced) reported no namespace
    finally:
        script.STARTED_BY.reset(token)
    assert not res["ok"] and "missing namespace" in res["error"], res


def test_refusal_does_not_wait_for_a_probe(node, monkeypatch):
    app, base = node
    _refuse(base, _login(base, "admin@example.com"))
    monkeypatch.setattr(app.console, "sandbox", None)
    app.console.probed.clear()  # as before any worker reported
    import time

    t = time.monotonic()
    why = app.console.refusal({"role": "operator"})
    assert time.monotonic() - t < 1
    assert "not probed yet" in why


def test_warn_runs_with_a_logged_warning(node, capfd, tmp_path):
    app, base = node
    admin, op = _login(base, "admin@example.com"), _login(base, "op@example.com")
    did = _dashboard(base, admin)
    tiles = requests.get(base + f"/dashboards/{did}/data", headers=op, timeout=60).json()["tiles"]
    assert "42" in json.dumps(tiles[0]["data"]), tiles
    assert "missing" not in requests.get(base + "/kpis/peak", headers=op, timeout=120).text
    assert _job(base, op).json() == {"error": "admins only"}  # as before: saving code is admin's anyway
    assert app.console.refusal({"role": "operator"}) is None

    # the log, from a node starting up with a layer missing (the fixture's start-up went before capture)
    from baler.single.app import App

    capfd.readouterr()
    a = App(tmp_path / "other", graph_in_memory=True)
    try:
        assert a.console.probed.wait(60)
    finally:
        a.close()
    err = capfd.readouterr().err
    assert f"Code confinement: namespace unavailable ({NO_NS}); Landlock " in err, err
    assert ("warning: code confinement is missing namespace: calc, rule, job and tile code runs anyway "
            "(setting code_confinement = warn)") in err, err


def test_the_log_says_so_whenever_the_missing_layers_change(node, capfd):
    app, _ = node

    class W:
        def __init__(self, got):
            self.sandbox = got

    full = {**app.console.sandbox, "network": "namespace", "caps": "dropped"}
    capfd.readouterr()
    app.console._noted(W(dict(full)))  # namespace back: changed, logged
    app.console._noted(W(dict(full)))  # the same again: not logged
    app.console._noted(W({**full, "hook": "failed (RuntimeError: x)"}))  # the hook gone: logged
    err = capfd.readouterr().err
    assert err.count("Code confinement: ") == 2, err
    assert "audit hook unavailable (failed (RuntimeError: x))" in err
    assert "warning: code confinement is missing audit hook" in err


def test_the_default_comes_from_the_environment_and_any_other_value_refuses(node, monkeypatch):
    app, base = node
    admin = _login(base, "admin@example.com")
    assert script.policy(app) == "warn"
    monkeypatch.setenv("BALER_CODE_CONFINEMENT", "refuse")
    assert script.policy(app) == "refuse"
    assert app.console.refusal({"role": "viewer"}).startswith("refused: code confinement is missing namespace")
    monkeypatch.setenv("BALER_CODE_CONFINEMENT", "refsue")  # a typo doesn't open the door
    assert script.policy(app) == "refuse"

    # refuse chosen while the environment already says refuse: recorded as a choice, so it outlives the variable
    monkeypatch.setenv("BALER_CODE_CONFINEMENT", "refuse")
    _refuse(base, admin)
    audit = requests.get(base + "/settings/audit", headers=admin, timeout=30).json()
    assert [(x["key"], x["after"]) for x in audit] == [("code_confinement", "refuse")]
    monkeypatch.delenv("BALER_CODE_CONFINEMENT")
    assert script.policy(app) == "refuse"

    # a stored value that isn't exactly "warn" refuses
    with app.pool.connection() as conn:
        conn.execute("UPDATE site_settings SET v = ? WHERE k = 'code_confinement'", (json.dumps("Warn "),))
    assert script.policy(app) == "refuse"
    site_settings.put(app, {"code_confinement": "warn"}, "admin@example.com")  # the table wins over the variable
    assert script.policy(app) == "warn"


# ------------------------------------------------------------------ who started a run: per request, and the engine's work

def test_who_started_a_run_never_outlives_its_request(tmp_path, monkeypatch):
    """With a fixed pool of server threads (BALER_WORKERS), an admin's Haystack write (whose caller is checked
    outside the routes) must not leave the admin as the starter of a later request on the same thread: every
    request starts anonymous."""
    from baler.single.app import App

    monkeypatch.setenv("BALER_WORKERS", "1")
    app = App(tmp_path / "data", graph_in_memory=True)
    for email, role in (("admin@example.com", "admin"), ("op@example.com", "operator")):
        app.accounts.create_user(email, PASSWORD, role)
    srv, base = _serve(app)
    try:
        admin, op = _login(base, "admin@example.com"), _login(base, "op@example.com")
        seen = []
        real = app.backend.read_page

        def spy(*a, **k):
            seen.append(script.STARTED_BY.get())
            return real(*a, **k)

        monkeypatch.setattr(app.backend, "read_page", spy)
        requests.post(base + "/api/hisWrite", headers={**admin, "Content-Type": "text/zinc"},
                      data='ver:"3.0"\nempty\n', timeout=30)
        requests.get(base + "/api/read", params={"filter": "site"}, headers=op, timeout=30)
        assert seen and all(x is script.ANONYMOUS for x in seen), seen
    finally:
        srv.shutdown()
        app.close()
    assert script.STARTED_BY.get() is None  # and this (non-request) thread is the engine's


def test_an_operators_tag_change_recomputes_its_calcs_as_the_engine(node, monkeypatch):
    """Refuse mode, a layer missing: an operator re-tags a calc's input. The calcs it reached are recomputed on
    their request (tagchanges.refresh), and that is the engine's work of admin-saved code: not refused."""
    import test_single_calcs_params as P

    app, base = node
    _refuse(base, _login(base, "admin@example.com"))
    runs = []
    real = app.console.run

    def spy(code, claims, *a, **k):
        res = real(code, claims, *a, **k)
        runs.append(res)
        return res

    monkeypatch.setattr(app.console, "run", spy)
    op = _login(base, "op@example.com")
    r = requests.post(base + "/tagging/apply", headers=op, timeout=120, json={"ops": [
        {"op": "move", "id": P.uri("s1.ahu1.dat"), "equip": "urn:equip:haystack:site:s1.ahu2"}]})
    assert r.status_code == 200, r.text
    assert runs, "the refresh ran no calc"
    assert not any(x.get("refused") for x in runs), runs
    assert "refused" not in r.text and "missing namespace" not in r.text, r.text
    with app.pool.connection() as conn:  # no failed-run record left by a refusal
        errs = [e for (e,) in conn.execute("SELECT error FROM calc_failed").fetchall()]
    assert not [e for e in errs if "confinement" in e], errs
