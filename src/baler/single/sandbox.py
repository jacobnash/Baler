"""
The cheap parts of a boundary around the workers that run calcs, rules, jobs and dashboard tiles
(baler.single.runner started with --sandbox). The console's workers don't get them: an admin
exploring data keeps the server's environment and the network.

Parent side (baler.single.script.Worker):
- `worker_env`: an allowlisted environment. No secrets, no database or data directory, no BALER_*
  but the worker's own limits.
- the worker starts in an empty temporary directory of its own (also its TMPDIR and HOME), removed
  when the worker is done.

Worker side (`enter`, before numpy starts any thread; then `guard` once the job starts):
- a network namespace, where the kernel lets an unprivileged process make one (it needs a user
  namespace: Docker's default seccomp profile refuses that, docker/seccomp/baler.json allows it, many
  hosts allow it). Nothing is up in it, not even loopback, and nothing can be brought up: right after
  unshare the worker drops every capability (`_drop_caps`: bounding, ambient, effective, permitted,
  inheritable), so it holds no CAP_NET_ADMIN in its own namespace (no `lo up`, no nf_tables, no raw or
  packet sockets). A namespace whose capabilities couldn't be dropped counts as missing;
- Landlock (Linux 5.13+), where the kernel has it: read-only access to the Python install, the code
  and the system libraries, read-write only to the worker's own directory, no execute anywhere, and
  (ABI 4, Linux 6.7+) no TCP connect or bind. Kernel-enforced, so ctypes can't undo it;
- an audit hook (`guard`) that refuses starting processes, every socket call, ctypes calls and
  signals. A hook is not a boundary: code that means to can get round it without ctypes (numpy's
  `__array_interface__` writes any address; `_posixsubprocess.fork_exec` raises no event; /proc/self/mem
  where Landlock is absent). Against such code only the kernel's parts hold, and those cover TCP (Landlock)
  or all IP (the namespace), not Unix sockets bound to a path.

Every layer is probed as the worker starts (`enter`, `probe`) and reported, active or not and why
(`layers`, `describe`, `missing`): the server logs it and shows it on /health, and the setting
code_confinement decides whether code non-admins start runs without one (script.Console.refusal).

What stays: the same user (so files that user can read, where Landlock is absent), and the same
kernel. A separate unprivileged user or a container per run is the real boundary
(todo/codedoors-item8.md).
"""

from __future__ import annotations

import os
import struct
import sys

# What a worker keeps of the server's environment: the interpreter's own settings, the allocator, the
# locale and thread counts, and its own limits. Everything else (credentials, BALER_DATA, BALER_*) stays out.
ENV_KEEP = frozenset({
    "PYTHONHOME", "PYTHONDONTWRITEBYTECODE", "PYTHONPYCACHEPREFIX", "PYTHONHASHSEED", "PYTHONIOENCODING",
    "PYTHONUTF8", "PYTHONMALLOC", "PYTHON_GIL", "PYTHONWARNINGS", "PYTHONNOUSERSITE",
    "LD_PRELOAD", "LD_LIBRARY_PATH", "MALLOC_CONF", "MALLOC_ARENA_MAX",
    "LANG", "LC_ALL", "LC_CTYPE", "TZ",
    "OMP_NUM_THREADS", "OPENBLAS_NUM_THREADS", "MKL_NUM_THREADS", "NUMEXPR_MAX_THREADS", "NUMEXPR_NUM_THREADS",
    "VECLIB_MAXIMUM_THREADS",
    "PYTHONUSERBASE", "PYTHONTZPATH", "TZDIR", "LC_NUMERIC", "LC_TIME",
    "SYSTEMROOT", "WINDIR",  # Windows: Python itself needs SYSTEMROOT
    "BALER_SCRIPT_MEM_MB", "BALER_SCRIPT_CPU_S", "BALER_SCRIPT_FT_RESERVE_MB",
})


def worker_env(home: str, environ=None) -> dict[str, str]:
    """The sandboxed worker's environment: the allowlist above, PYTHONPATH made absolute (the worker
    runs in another directory) with this process's own `baler` first (so it runs the same code), and
    its directory as TMPDIR and HOME."""
    environ = os.environ if environ is None else environ
    env = {k: v for k, v in environ.items() if k in ENV_KEEP}
    here = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))  # .../src of this baler
    path = [here] + [os.path.abspath(p) for p in environ.get("PYTHONPATH", "").split(os.pathsep) if p]
    import site

    user = site.getusersitepackages() if site.ENABLE_USER_SITE else None
    if user and user in sys.path:  # packages installed with --user: found from HOME, which is about to change
        path.append(user)
    if sys.platform == "win32" and "PATH" in environ:  # DLLs (conda's numpy) are found on PATH there
        env["PATH"] = environ["PATH"]
    env["PYTHONPATH"] = os.pathsep.join(dict.fromkeys(path))
    env.setdefault("PYTHONDONTWRITEBYTECODE", "1")
    for k in ("TMPDIR", "TEMP", "TMP", "HOME"):
        env[k] = home
    return env


# ------------------------------------------------------------------ worker side: namespaces and Landlock

_CLONE_NEWUSER, _CLONE_NEWNET = 0x10000000, 0x40000000
_SYS_CREATE, _SYS_ADD, _SYS_RESTRICT = 444, 445, 446  # every architecture's table but alpha's
_ALPHA = os.uname().machine.startswith("alpha") if hasattr(os, "uname") else False
_PR_SET_NO_NEW_PRIVS = 38
_PR_CAPBSET_DROP, _PR_CAP_AMBIENT, _PR_CAP_AMBIENT_CLEAR_ALL = 24, 47, 4
_LINUX_CAPABILITY_VERSION_3 = 0x20080522
# landlock access rights (linux/landlock.h), by the ABI version that added them
_EXECUTE, _WRITE_FILE, _READ_FILE, _READ_DIR = 1, 2, 4, 8
_REMOVE_DIR, _REMOVE_FILE, _MAKE_CHAR, _MAKE_DIR, _MAKE_REG = 16, 32, 64, 128, 256
_MAKE_SOCK, _MAKE_FIFO, _MAKE_BLOCK, _MAKE_SYM = 512, 1024, 2048, 4096
_REFER, _TRUNCATE, _IOCTL_DEV = 1 << 13, 1 << 14, 1 << 15  # ABI 2, 3, 5
_NET_BIND_TCP, _NET_CONNECT_TCP = 1, 2  # ABI 4
_SCOPE_ABSTRACT_UNIX, _SCOPE_SIGNAL = 1, 2  # ABI 6 (Linux 6.12): no signals, no abstract Unix sockets outside
_FILE_ONLY = _EXECUTE | _WRITE_FILE | _READ_FILE | _TRUNCATE | _IOCTL_DEV  # what a rule on a file may grant


def _libc():
    import ctypes

    libc = ctypes.CDLL(None, use_errno=True)
    libc.syscall.restype = ctypes.c_long
    return ctypes, libc


def _errno_name(e: int) -> str:
    import errno

    return f"{errno.errorcode.get(e, e)}, {os.strerror(e)}" if e else "no error number"


def _netns() -> str:
    """A new network namespace (inside a new user namespace: no privilege needed where the kernel allows
    one). Must run before any thread starts. Returns 'namespace', or why not."""
    if not sys.platform.startswith("linux"):
        return f"not on {sys.platform}"
    try:
        if hasattr(os, "unshare"):
            os.unshare(_CLONE_NEWUSER | _CLONE_NEWNET)
        else:  # Python < 3.12
            ctypes, libc = _libc()
            if libc.unshare(_CLONE_NEWUSER | _CLONE_NEWNET) != 0:
                e = ctypes.get_errno()
                raise OSError(e, os.strerror(e))
    except OSError as exc:
        return f"refused (unshare: {_errno_name(exc.errno) if exc.errno else exc})"
    return "namespace"


def _caps_status() -> dict[str, int]:
    with open("/proc/self/status") as f:
        return {k: int(v, 16) for k, _, v in (ln.partition(":\t") for ln in f.read().splitlines())
                if k in ("CapInh", "CapPrm", "CapEff", "CapBnd", "CapAmb")}


def _drop_caps() -> str:
    """Drop every capability this process holds (in a new user namespace that is all of them, over that
    namespace): the bounding set, the ambient set, then effective, permitted and inheritable (capset). Returns
    "dropped", or "dropped (bounding set kept: ...)" where dropping from the bounding set was refused (Ubuntu's
    AppArmor denies CAP_SETPCAP in an unprivileged user namespace; with nothing permitted and no exec, the
    bounding set gives nothing back). Raises OSError if any other step fails or CapEff/CapPrm aren't 0 after.
    Before Landlock, single-threaded."""
    if not sys.platform.startswith("linux"):
        raise OSError(f"not on {sys.platform}")
    import errno

    ctypes, libc = _libc()
    try:
        with open("/proc/sys/kernel/cap_last_cap") as f:
            last = int(f.read())
    except (OSError, ValueError):
        last = 63
    ul = ctypes.c_ulong
    note = ""
    for cap in range(last + 1):
        if libc.prctl(ctypes.c_int(_PR_CAPBSET_DROP), ul(cap), ul(0), ul(0), ul(0)) != 0:
            e = ctypes.get_errno()
            if e == errno.EPERM:  # no CAP_SETPCAP to use: none of the rest would go either
                note = f" (bounding set kept: PR_CAPBSET_DROP {cap}: {_errno_name(e)})"
                break
            if e != errno.EINVAL:  # EINVAL: a capability this kernel doesn't have
                raise OSError(e, f"PR_CAPBSET_DROP {cap}: {_errno_name(e)}")
    if libc.prctl(ctypes.c_int(_PR_CAP_AMBIENT), ul(_PR_CAP_AMBIENT_CLEAR_ALL), ul(0), ul(0), ul(0)) != 0:
        e = ctypes.get_errno()
        if e != errno.EINVAL:  # EINVAL: a kernel before ambient capabilities (4.3)
            raise OSError(e, f"PR_CAP_AMBIENT_CLEAR_ALL: {_errno_name(e)}")
    header = (ctypes.c_uint32 * 2)(_LINUX_CAPABILITY_VERSION_3, 0)  # this process
    data = (ctypes.c_uint32 * 6)()  # two struct __user_cap_data_struct, all zero
    if libc.capset(header, data) != 0:
        e = ctypes.get_errno()
        raise OSError(e, f"capset: {_errno_name(e)}")
    left = {k: v for k, v in _caps_status().items() if k in ("CapEff", "CapPrm") and v}
    if left:
        raise OSError(0, "still held: " + ", ".join(f"{k} {v:#x}" for k, v in left.items()))
    return "dropped" + note


def _no_new_privs() -> str:
    """prctl(PR_SET_NO_NEW_PRIVS, 1): no exec can grant privileges again (setuid, file capabilities). "set" or
    why not."""
    if not sys.platform.startswith("linux"):
        return f"not on {sys.platform}"
    try:
        ctypes, libc = _libc()
        ul = ctypes.c_ulong
        if libc.prctl(ctypes.c_int(_PR_SET_NO_NEW_PRIVS), ul(1), ul(0), ul(0), ul(0)) != 0:
            e = ctypes.get_errno()
            return f"failed ({_errno_name(e)})"
    except Exception as exc:  # noqa: BLE001 - reported, never fatal
        return f"failed ({exc})"
    return "set"


def _read_roots() -> list[str]:
    """What the worker may read: the interpreter, its library and site-packages, the code on sys.path and
    the system's shared libraries and time zones; not /etc (but the loader's cache and the local zone),
    /home, /proc (but its own) or the data directory."""
    roots = [*sys.path, sys.prefix, sys.exec_prefix, sys.base_prefix, sys.base_exec_prefix,
             "/usr", "/lib", "/lib64", "/lib32", "/etc/ld.so.cache", "/etc/localtime", "/dev/urandom",
             "/sys/devices/system/cpu", f"/proc/{os.getpid()}"]
    return list(dict.fromkeys(os.path.abspath(r) for r in roots if r and os.path.exists(r)))


def _landlock(home: str, granted: list, skipped: list) -> int:
    """Restrict this process (and what it starts) with Landlock. Returns the ABI used (0: none); `granted`
    gets the paths it may read, `skipped` the rules the kernel refused."""
    if not sys.platform.startswith("linux"):
        raise OSError(f"not on {sys.platform}")
    if _ALPHA:
        raise OSError("Landlock's syscall numbers differ on alpha")
    import stat

    ctypes, libc = _libc()
    abi = libc.syscall(ctypes.c_long(_SYS_CREATE), None, ctypes.c_size_t(0), ctypes.c_uint32(1))  # LANDLOCK_CREATE_RULESET_VERSION
    if abi < 1:  # no Landlock: say why (ENOSYS: kernel without it; EOPNOTSUPP: off at boot; EPERM: seccomp)
        e = ctypes.get_errno()
        raise OSError(e, f"landlock_create_ruleset: {_errno_name(e)}")
    fs = (1 << 13) - 1  # ABI 1: EXECUTE .. MAKE_SYM
    if abi >= 2:
        fs |= _REFER
    if abi >= 3:
        fs |= _TRUNCATE
    if abi >= 5:
        fs |= _IOCTL_DEV
    net = _NET_BIND_TCP | _NET_CONNECT_TCP if abi >= 4 else 0
    if abi >= 6:
        attr = struct.pack("=QQQ", fs, net, _SCOPE_ABSTRACT_UNIX | _SCOPE_SIGNAL)
    else:
        attr = struct.pack("=QQ", fs, net) if abi >= 4 else struct.pack("=Q", fs)
    buf = ctypes.create_string_buffer(attr, len(attr))
    rs = libc.syscall(ctypes.c_long(_SYS_CREATE), buf, ctypes.c_size_t(len(attr)), ctypes.c_uint32(0))
    if rs < 0:
        e = ctypes.get_errno()
        raise OSError(e, f"landlock_create_ruleset: {os.strerror(e)}")
    try:
        rw = (_READ_FILE | _READ_DIR | _WRITE_FILE | _REMOVE_DIR | _REMOVE_FILE | _MAKE_DIR | _MAKE_REG
              | _MAKE_SYM | _REFER | _TRUNCATE) & fs
        rules = [(p, _READ_FILE | _READ_DIR) for p in _read_roots()]
        rules += [("/dev/null", _READ_FILE | _WRITE_FILE | _TRUNCATE), (home, rw)]
        for path, access in rules:
            try:
                fd = os.open(path, os.O_PATH | os.O_CLOEXEC)
            except OSError:
                continue
            try:
                if not stat.S_ISDIR(os.fstat(fd).st_mode):
                    access &= _FILE_ONLY
                rule = struct.pack("=Qi", access & fs, fd)  # struct landlock_path_beneath_attr (packed)
                rb = ctypes.create_string_buffer(rule, len(rule))
                if libc.syscall(ctypes.c_long(_SYS_ADD), ctypes.c_int(rs), ctypes.c_int(1), rb, ctypes.c_uint32(0)) != 0:
                    e = ctypes.get_errno()  # that path isn't granted (less to read, not less sandbox): noted
                    skipped.append(f"{path}: {os.strerror(e)}")
                    continue
                granted.append(path)
            finally:
                os.close(fd)
        ul = ctypes.c_ulong
        if libc.prctl(ctypes.c_int(_PR_SET_NO_NEW_PRIVS), ul(1), ul(0), ul(0), ul(0)) != 0:
            e = ctypes.get_errno()
            raise OSError(e, f"no_new_privs: {os.strerror(e)}")
        if libc.syscall(ctypes.c_long(_SYS_RESTRICT), ctypes.c_int(rs), ctypes.c_uint32(0)) != 0:
            e = ctypes.get_errno()
            raise OSError(e, f"landlock_restrict_self: {os.strerror(e)}")
    finally:
        os.close(rs)
    return abi


def enter() -> dict:
    """The worker's first act, single-threaded: a network namespace, every capability dropped, and Landlock
    where the kernel allows them. Returns what it got, for the server to report."""
    try:
        got = {"network": _netns()}
    except Exception as exc:  # noqa: BLE001 - never stop the worker: the server reports what it lacks
        got = {"network": f"failed ({exc})"}
    try:  # with or without the namespace, before Landlock
        got["caps"] = _drop_caps()
    except Exception as exc:  # noqa: BLE001 - reported; a namespace that keeps its capabilities counts as missing
        got["caps"] = f"kept ({exc.strerror if isinstance(exc, OSError) and exc.strerror else exc})"
    got["no_new_privs"] = _no_new_privs()  # here too, not only in Landlock: it holds on a kernel without it
    granted: list = []
    skipped: list = []
    try:
        got["landlock"] = _landlock(os.getcwd(), granted, skipped)
    except Exception as exc:  # noqa: BLE001 - e.g. a seccomp profile that refuses the calls: the hook still holds
        got["landlock"], got["landlock_error"] = 0, (exc.strerror if isinstance(exc, OSError) and exc.strerror
                                                     else str(exc))
    if skipped:
        got["landlock_skipped"] = skipped
    if got["landlock"]:
        got["readable"] = granted  # the server checks its data directory isn't under one (exposed_by)
    got.update(probe())
    return got


# ------------------------------------------------------------------ what the worker got, in plain words

_PROBE_EVENT = "baler.sandbox.probe"
_hook_seen: list = []


def _probe_hook(event: str, _args) -> None:
    if event == _PROBE_EVENT:
        _hook_seen.append(1)


def probe(environ=None, cwd: str | None = None) -> dict:
    """The parts the worker checks for itself, as it starts: its environment is the allowlist, its directory is
    an empty private one (also TMPDIR and HOME), and audit hooks fire (the guard is one, added when the job
    starts). Each is "ok" or why not."""
    environ = os.environ if environ is None else environ
    out = {}
    extra = sorted(k for k in environ if k not in ENV_KEEP | {"PYTHONPATH", "TMPDIR", "TEMP", "TMP", "HOME", "PATH"}
                   or (k == "PATH" and sys.platform != "win32"))
    out["env"] = f"unexpected variables: {', '.join(extra)}" if extra else "ok"
    try:
        here = os.path.realpath(cwd or os.getcwd())
        import stat
        import tempfile

        why = []
        if not os.path.basename(here).startswith("baler-worker-"):
            why.append(f"working directory is {here}, not a baler-worker-* directory")
        elif os.listdir(here):
            why.append("its directory isn't empty")
        elif stat.S_IMODE(os.stat(here).st_mode) & 0o077:
            why.append("its directory is open to other users")
        for k in ("TMPDIR", "HOME"):
            if os.path.realpath(environ.get(k) or "/") != here:
                why.append(f"{k} isn't its directory")
        if environ is os.environ and os.path.realpath(tempfile.gettempdir()) != here:
            why.append("tempfile.gettempdir() isn't its directory")
        out["tempdir"] = "; ".join(why) or "ok"
    except OSError as exc:
        out["tempdir"] = f"failed ({exc})"
    try:
        if _probe_hook not in _HOOKED:
            sys.addaudithook(_probe_hook)
            _HOOKED.append(_probe_hook)
        n = len(_hook_seen)
        sys.audit(_PROBE_EVENT)
        out["hook"] = "ok" if len(_hook_seen) > n else "an audit hook was added but didn't fire"
    except Exception as exc:  # noqa: BLE001 - reported, never fatal
        out["hook"] = f"failed ({type(exc).__name__}: {exc})"
    return out


_HOOKED: list = []

# (key in what `enter` returns, the layer's name in plain words)
LAYERS = (("namespace", "namespace"), ("landlock", "Landlock"), ("env", "environment scrub"),
          ("tempdir", "private temp dir"), ("hook", "audit hook"))


def layers(got: dict | None) -> dict:
    """Each layer: {"active": bool, "detail": str}, from what a sandboxed worker reported (`enter`)."""
    got = got or {}
    out = {}
    net, caps = got.get("network"), got.get("caps")
    if net == "namespace" and not str(caps or "").startswith("dropped"):  # fails closed: CAP_NET_ADMIN in it reaches netfilter
        out["namespace"] = {"active": False,
                            "detail": f"namespace, but capabilities {caps or 'not reported dropped'}"}
    else:
        kept = str(caps)[len("dropped"):].strip()  # e.g. "(bounding set kept: PR_CAPBSET_DROP 0: EPERM, ...)"
        out["namespace"] = {"active": net == "namespace",
                            "detail": "network namespace, no network, no capabilities" + (f" {kept}" if kept else "")
                            if net == "namespace" else (net or "not reported")}
    abi = got.get("landlock") or 0
    if abi:
        d = f"ABI {abi}" + ("" if abi >= 4 else ", files only: no TCP rules before ABI 4")
        if got.get("landlock_skipped"):
            d += f", {len(got['landlock_skipped'])} path(s) skipped"
        if got.get("data_dir_readable"):  # Landlock is up but doesn't keep the database from code: not this layer
            out["landlock"] = {"active": False, "detail": f"{d}, but the data directory is under "
                                                          f"{got['data_dir_readable']}, which workers may read"}
        else:
            out["landlock"] = {"active": True, "detail": d}
    else:
        out["landlock"] = {"active": False, "detail": got.get("landlock_error")
                           or ("not reported" if "landlock" not in got else "unavailable, no reason given")}
    for key in ("env", "tempdir", "hook"):
        v = got.get(key)
        out[key] = {"active": v == "ok", "detail": "ok" if v == "ok" else (v or "not reported")}
    return out


def describe(got: dict | None) -> str:
    """One line for the log and /health, e.g. "Code confinement: namespace unavailable (refused (unshare: EPERM,
    ...)); Landlock active (ABI 4); environment scrub active; private temp dir active; audit hook active"."""
    if got is None:
        return "Code confinement: not probed yet (no sandboxed worker has started)"
    ls = layers(got)
    words = []
    for key, name in LAYERS:
        x = ls[key]
        if x["active"]:
            words.append(f"{name} active" + (f" ({x['detail']})" if key == "landlock" else ""))
        elif key == "landlock" and got.get("landlock"):
            words.append(f"{name} incomplete ({x['detail']})")
        else:
            words.append(f"{name} unavailable ({x['detail']})")
    return "Code confinement: " + "; ".join(words)


def missing(got: dict | None) -> list[str]:
    """The layers' names (plain words) that aren't active; all of them before any worker has reported."""
    ls = layers(got) if got is not None else {}
    return [name for key, name in LAYERS if not ls.get(key, {}).get("active")]


def exposed_by(got: dict | None, data_dir) -> str | None:
    """The path a sandboxed worker may read that holds `data_dir` (e.g. a data directory inside the source
    tree on PYTHONPATH), or None. The server warns: there, Landlock doesn't keep the database from code."""
    data = os.path.realpath(data_dir)
    for root in (got or {}).get("readable") or []:
        root = os.path.realpath(root)
        if data == root or data.startswith(root.rstrip(os.sep) + os.sep):
            return root
    return None


# ------------------------------------------------------------------ the audit hook

SPAWN = ("os.fork", "os.forkpty", "os.exec", "os.posix_spawn", "os.spawn", "os.system", "subprocess.Popen",
         "pty.spawn", "os.startfile")
# every socket made, and every name lookup (before any packet: a lookup is a packet to a resolver)
NETWORK = ("socket.__new__", "socket.connect", "socket.bind", "socket.sendto", "socket.sendmsg",
           "socket.getaddrinfo", "socket.gethostbyname", "socket.gethostbyaddr", "socket.getnameinfo")
# signalling another process (the server, or anything of its user's): a kill is the hook's to refuse where
# Landlock's signal scope (ABI 6) is absent, and `signal.pidfd_send_signal` raises no event at all
SIGNAL = ("os.kill", "os.killpg", "signal.pthread_kill")
# loading a library, or calling or reading through ctypes: how code would reach round the hook
CTYPES = ("ctypes.dlopen", "ctypes.dlsym", "ctypes.dlsym/handle", "ctypes.call_function", "ctypes.string_at",
          "ctypes.wstring_at", "ctypes.cdata", "ctypes.cdata/buffer", "ctypes.addressof")


def guard(sandboxed: bool):
    """The worker's audit hook, added when its job starts (a hook can't be removed once added). Every
    worker refuses to start processes; a sandboxed one also refuses sockets, lookups, ctypes and signals.
    Not a boundary: `_posixsubprocess.fork_exec` raises no event, and numpy's `__array_interface__` reaches any
    address without ctypes; only what the kernel enforces (namespace, Landlock) holds against those."""
    refused = {e: "starting a process" for e in SPAWN}
    if sandboxed:
        refused.update({e: "the network" for e in NETWORK}, **{e: "ctypes" for e in CTYPES},
                       **{e: "signalling a process" for e in SIGNAL})

    def hook(event: str, _args) -> None:
        what = refused.get(event)
        if what:
            raise PermissionError(f"{what} isn't allowed here ({event})")

    return hook
