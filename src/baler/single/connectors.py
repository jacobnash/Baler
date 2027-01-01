"""Field connectors: BACnet and Modbus through Windrow, run by single-node.

Windrow (the BACnet/Modbus gateway) runs as a child process of this one when
it's installed (`pip install 'baler[single,mqtt,bacnet]'`) and an admin has
turned it on: Baler starts `python -m windrow.api` on loopback, with a
device account it made for it, pointed at its own MQTT broker; restarts it
if it exits (1 s, doubling to 60 s); stops it with the server. A Windrow that
exits because it doesn't know an option it's started with (an older build than
this server expects) is a fault with its cause in words (fault_text): the state
below and the connector alarm both say that sentence. Nothing else
to install or run, and its readings, tags, alarms and the command channel
are the ones compose uses.

Why a child and not a sidecar container (both were tried): the child is one install and one process tree,
shares the data directory and the broker on loopback, and needs no second
image, network or credentials handed over by hand. A container is still
documented for a Windrow on another host (a building's own network), which
is the same as compose's edge node.

    GET   /connectors                 state: installed, settings, running, problem, interfaces, log tail
    POST  /connectors/bacnet          admin: {enabled, address, site, foreign, ttl, network, limits}
    *     /connectors/bacnet/api/...  Windrow's own API, through Baler: reads for
                                      operators, changes for admins; no /write (commands
                                      go through Baler's guarded /writes). A connection with
                                      forward_alarms changes the controller, so turning it on, or
                                      moving such a connection to another controller, follows the
                                      command switch: commands on for the site, a {reason}, and
                                      a row in the write audit. Turning commands off turns it off
    POST  /connectors/map             operator: an equip onto a site {equip, site, dis, template}
    POST  /connectors/bacnet/retry/<id>  operator: read a failed connection again now
    GET   /connectors/audit           operator: the changes and refused attempts, newest first

Who does what: turning BACnet on, the interface, port and BBMD, discovery
(it broadcasts on the building's control network) and adding, changing or
stopping connections are an integrator's job, admins only, and audited with
refusals. Operators see health, last values and errors, and can retry a
failed connection. Discovery runs at most once every WHOIS_GAP seconds.

BACnet stays off until an admin picks the interface: Who-Is goes to every
device on that network, so it's never a default."""

from __future__ import annotations

import collections
import contextlib
import importlib.util
import ipaddress
import json
import os
import re
import secrets
import socket
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

from baler import sparql_terms as sq
from baler.single import write_guard

SCHEMA = "CREATE TABLE IF NOT EXISTS connector_settings (name TEXT PRIMARY KEY, value TEXT NOT NULL, by TEXT, ts REAL)"
# Every change to the connectors - settings, discovery, connections - and every refused attempt, like
# the command switch's audit (writes.py): who, what, when, and whether it went through.
AUDIT_SCHEMA = """CREATE TABLE IF NOT EXISTS connector_audit (
    id INTEGER PRIMARY KEY, ts REAL NOT NULL, who TEXT, action TEXT NOT NULL, target TEXT,
    detail TEXT, ok INTEGER NOT NULL, error TEXT)"""
# Who stopped each connection that was stopped by hand, and when (notices): one row per equipment, by its topic
# prefix, gone when a connection is made there again.
STOPPED_SCHEMA = """CREATE TABLE IF NOT EXISTS connector_stopped (
    prefix TEXT PRIMARY KEY, connection TEXT NOT NULL, ts REAL NOT NULL, who TEXT)"""
# Who-Is goes to every device on the network, and a router forwards it onto slow MS/TP trunks: one
# discovery at most every this many seconds, however often someone clicks.
WHOIS_GAP = float(os.environ.get("BALER_WHOIS_GAP", "30"))
# the longest that turning alarm receiving off may hold up its caller (a sweep also ends overrides), and that a change
# to a connection waits for another
ALARMS_S = 5.0
BUSY = "another change to a connection is under way: try again in a moment"
DEFAULTS = {"enabled": False, "address": "", "site": "local", "foreign": "", "ttl": 300, "network": None, "limits": {}}
# how many messages a minute each BACnet network should carry at most: {network number, "" for the one this server is
# on: messages}. Baler's own, never passed to the driver: it warns (the page), and changing it restarts nothing
LOAD_EVERY, LOAD_SAMPLES = 15.0, 41  # the driver's count of what it sent, kept for ten minutes (sample_load)
INSTANCE = "baler"  # the instance id of the Windrow Baler runs itself (cmd/<site>/baler/...)

# Windrow's API through Baler: (method, path pattern, role). A path segment
# "*" is any one id. Anything else is refused - /write above all, since a
# command must pass Baler's levels, limits, rate and audit (writes.py).
_ALLOWED = [
    ("GET", "status", "operator"), ("GET", "bacnet/network", "operator"), ("GET", "connections", "operator"),
    ("GET", "connections/*/alarms", "operator"), ("GET", "connections/*/schedules", "operator"),
    ("GET", "devices", "operator"), ("GET", "jobs", "operator"), ("GET", "jobs/*", "operator"),
    ("GET", "announced", "operator"), ("GET", "modbus/connections", "operator"),
    ("POST", "discover", "admin"), ("POST", "discover/routers", "admin"), ("POST", "learn", "admin"),
    ("POST", "schedules", "admin"), ("POST", "jobs", "admin"),
    ("POST", "connections", "admin"), ("PATCH", "connections/*", "admin"), ("DELETE", "connections/*", "admin"),
    ("PATCH", "connections/*/credential", "admin"),
    ("POST", "modbus/discover", "admin"), ("POST", "modbus/test-read", "admin"),
    ("POST", "modbus/connections", "admin"), ("PATCH", "modbus/connections/*", "admin"),
    ("DELETE", "modbus/connections/*", "admin"), ("PATCH", "modbus/connections/*/credential", "admin"),
    ("PATCH", "devices/*", "admin"),
]


def allowed(method: str, path: str) -> str | None:
    """The role Windrow's `path` needs for `method`, or None: not through Baler."""
    parts = path.strip("/").split("/")
    for m, pattern, role in _ALLOWED:
        pat = pattern.split("/")
        if m == method and len(pat) == len(parts) and all(p in ("*", q) for p, q in zip(pat, parts)):
            return role
    return None


def python() -> str:
    """The Python that runs Windrow: this one (the bacnet extra), or BALER_WINDROW_PYTHON for a
    Windrow installed in its own environment."""
    return os.environ.get("BALER_WINDROW_PYTHON") or sys.executable


_INSTALLED: dict[str, bool] = {}


def installed() -> bool:
    py = python()
    if py == sys.executable:
        return importlib.util.find_spec("windrow") is not None
    if py not in _INSTALLED:
        _INSTALLED[py] = subprocess.run([py, "-c", "import windrow.api"], capture_output=True, check=False).returncode == 0
    return _INSTALLED[py]


def interfaces() -> list[dict]:
    """This host's IPv4 interfaces, as Windrow's --address wants them (ip/prefix)."""
    import psutil

    out = []
    for name, addrs in psutil.net_if_addrs().items():
        for a in addrs:
            if a.family == socket.AF_INET and a.netmask:
                net = ipaddress.IPv4Network(f"{a.address}/{a.netmask}", strict=False)
                out.append({"name": name, "address": f"{a.address}/{net.prefixlen}", "loopback": net.is_loopback})
    return sorted(out, key=lambda i: (i["loopback"], i["name"]))


def check_address(value: str) -> str:
    """`ip/prefix` or `ip/prefix:port` on this host; ValueError otherwise."""
    value = (value or "").strip()
    host, _, port = value.partition(":")
    try:
        iface = ipaddress.IPv4Interface(host)
        if port and not 1 <= int(port) <= 65535:
            raise ValueError
    except ValueError:
        raise ValueError("address is ip/prefix, optionally :port (e.g. 10.0.0.5/24 or 10.0.0.5/24:47808)") from None
    if "/" not in host:
        raise ValueError("say the network's prefix too (e.g. /24): the BACnet driver looks for devices on all of it")
    if str(iface.ip) not in {i["address"].split("/")[0] for i in interfaces()}:
        raise ValueError(f"{iface.ip} isn't an address of this host")
    return value


def check_limits(value) -> dict:
    if not isinstance(value, dict) or not all(re.fullmatch(r"\d{0,5}", k) for k in value):
        raise ValueError("limits is {network number: messages a minute}, with \"\" for the network this server is on")
    kept = {k: v for k, v in value.items() if v not in (None, "")}
    if not all(isinstance(v, (int, float)) and not isinstance(v, bool) and 1 <= v <= 1e6 for v in kept.values()):
        raise ValueError("a limit is a number of messages a minute, 1 or more")
    return kept


QUICK_S = 10.0  # a Windrow up longer than this (and 3 times as long as its refused start took) did start
_OPTION = re.compile(r"(?<![\w-])--[a-z][a-z0-9-]*")
_COV = re.compile(r"COV (?P<what>not available|subscribe failed|subscribed) for (?P<obj>[\w-]+,\d+) ")
_UNKNOWN = ": error: unrecognized arguments:"


def start_fault(code: int, argv: list[str], lines: list[str]) -> dict | None:
    """Why a child didn't start, when its argument parser said it doesn't know an option (exit 2, a usage line
    and "unrecognized arguments" among `lines`), or None. Of the child's words nothing is kept but the names of
    options this server passed itself (argv: `python -m windrow.api`, then name, value pairs): never a value,
    since the sentence made of this is the alarm's, which people who can't read the connector's log read."""
    refused = next((ln.split(_UNKNOWN, 1)[1] for ln in reversed(lines) if _UNKNOWN in ln), None)
    if code != 2 or refused is None or not any(ln.lstrip().startswith("usage:") for ln in lines):
        return None
    passed = set(argv[3::2])
    return {"arguments": [n for n in dict.fromkeys(_OPTION.findall(refused)) if n in passed]}


def fault_text(fault: dict) -> str:
    """A start fault in words: what the Connectors page and the connector alarm both say. What happened and what to
    do come first: a notification's subject is cut (notify._subject_body), and the option names can be many."""
    names = ", ".join(fault["arguments"])
    return ("The BACnet driver rejected its start arguments. Update it to the version this server expects"
            + (f" (this one does not know {names})" if names else "")
            + ". The version installed is older or different, so it reads nothing until it is updated; it then starts "
            "by itself.")


class Windrow:
    """The child process and its settings."""

    def __init__(self, app):
        self.app = app
        self.dir = Path(app.data) / "windrow"
        self.secret = secrets.token_urlsafe(24)  # new each start: only this process talks to it
        self.port = 0
        self.proc: subprocess.Popen | None = None
        self.log: collections.deque[str] = collections.deque(maxlen=200)
        self.sent: collections.deque[tuple[float, dict]] = collections.deque(maxlen=LOAD_SAMPLES)  # sample_load
        self.cov_polled: dict[str, str] = {}  # object asked for by change of value but polled -> why (note_cov)
        self.started_at: float | None = None
        self.restarts = 0
        self.last_exit: dict | None = None
        self.fault: dict | None = None  # why its last start failed (start_fault), and since when: current()
        self._lock = threading.Lock()
        self.alarm_lock = threading.Lock()  # held while a connection is changed, or its alarms are turned off
        self._wake = threading.Event()
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None

    @contextlib.contextmanager
    def changing(self):
        """Hold alarm_lock. Yields False if it isn't free within ALARMS_S (the driver may be hanging)."""
        got = self.alarm_lock.acquire(timeout=ALARMS_S)
        try:
            yield got
        finally:
            if got:
                self.alarm_lock.release()

    # --- settings
    def settings(self) -> dict:
        with self.app.pool.connection() as conn:
            row = conn.execute("SELECT value, by, ts FROM connector_settings WHERE name = 'bacnet'").fetchone()
        out = {**DEFAULTS, **(json.loads(row[0]) if row else {})}
        if row:
            out["changed_by"], out["changed_at"] = row[1], row[2]
        return out

    def save(self, req: dict, who: str) -> dict:
        cur = {k: v for k, v in self.settings().items() if k in DEFAULTS}
        new = {**cur, **{k: req[k] for k in DEFAULTS if k in req}}
        new["enabled"] = new["enabled"] is True
        if new["enabled"] and not new["address"]:
            raise ValueError("pick the network interface for BACnet first")
        if new["address"]:
            new["address"] = check_address(new["address"])
        site = str(new["site"] or "").strip()
        if not site or "/" in site or "@" in site or "#" in site or "+" in site or " " in site:
            raise ValueError("site is a short id without spaces, '/', '@', '#' or '+' (e.g. hospital-a)")
        new["site"] = site
        new["ttl"] = int(new["ttl"] or 300)
        new["network"] = None if new["network"] in (None, "") else int(new["network"])
        new["foreign"] = str(new["foreign"] or "").strip()
        new["limits"] = check_limits(new["limits"])
        with self.app.pool.connection() as conn:
            conn.execute("INSERT INTO connector_settings (name, value, by, ts) VALUES ('bacnet', ?, ?, ?) "
                         "ON CONFLICT(name) DO UPDATE SET value = excluded.value, by = excluded.by, ts = excluded.ts",
                         (json.dumps(new), who, time.time()))
        if set(req) != {"limits"}:
            self.restart()
        return self.settings()

    # --- the device account Windrow logs in to the broker with
    def _device(self, site: str) -> tuple[str, str]:
        name = f"windrow@{site}"
        cred = self.dir / "device.json"
        saved = json.loads(cred.read_text()) if cred.exists() else {}
        if saved.get("name") == name and self.app.accounts.check_device(name, saved.get("password", "")):
            return name, saved["password"]
        password = secrets.token_urlsafe(24)
        if self.app.accounts.get_user_by_email(name) is None:
            self.app.accounts.create_user(name, password, role="device", display_name="Windrow (run by Baler)")
        else:  # the file was lost: set a new password on the account this node made
            from baler import auth

            with self.app.pool.connection() as conn:
                conn.execute("UPDATE users SET password_hash = ? WHERE email = ? AND role = 'device'",
                             (auth.hash_password(password), name))
        self._save({"name": name, "password": password})
        return name, password

    def _save(self, cred: dict) -> None:
        self.dir.mkdir(parents=True, exist_ok=True)
        fd = os.open(self.dir / "device.json", os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w") as f:
            json.dump(cred, f)

    def _command_key(self, site: str) -> str:
        """The key Baler signs this Windrow's commands with (baler.command_sign), kept with its broker password
        in device.json; a new one when that's gone or no longer the live key for (site, "baler")."""
        cred = self.dir / "device.json"
        saved = json.loads(cred.read_text()) if cred.exists() else {}
        key = saved.get("command_key")
        live = self.app.command_keys.live_kid(site, INSTANCE)
        if key and live and key.partition(".")[0] == live:
            return key
        key = self.app.command_keys.issue(site, INSTANCE, "Baler (its own Windrow)", account=saved.get("name"))
        self._save({**saved, "command_key": key})
        return key

    def command(self, cfg: dict) -> tuple[list[str], dict]:
        """The child's command line and environment."""
        if self.app.mqtt is None:
            raise RuntimeError("Baler's MQTT broker is off (BALER_MQTT_PORT=0, or the mqtt extra isn't installed)")
        name, password = self._device(cfg["site"])
        key = self._command_key(cfg["site"])
        with socket.socket() as s:
            s.bind(("127.0.0.1", 0))
            self.port = s.getsockname()[1]
        address = cfg["address"] if ":" in cfg["address"] else f"{cfg['address']}:47808"
        d = self.dir
        cmd = [python(), "-m", "windrow.api", "--host", "127.0.0.1", "--port", str(self.port),
               "--mqtt-host", "127.0.0.1", "--mqtt-port", str(self.app.mqtt.port),
               "--site-id", cfg["site"], "--instance-id", INSTANCE, "--address", address,
               "--state-file", str(d / "connections.json"), "--modbus-state-file", str(d / "modbus-connections.json"),
               "--devices-state-file", str(d / "devices.json"), "--announce-state-file", str(d / "announced.json"),
               "--command-state-file", str(d / "command-counter.json")]
        if cfg["foreign"]:
            cmd += ["--foreign", cfg["foreign"], "--ttl", str(cfg["ttl"])]
        if cfg["network"] is not None:
            cmd += ["--network", str(cfg["network"])]
        # no colours: a newer Python's argparse colours its refusal when told to, and start_fault reads it
        inherited = {k: v for k, v in os.environ.items() if k not in ("FORCE_COLOR", "PYTHON_COLORS")}
        env = {**inherited, "NO_COLOR": "1", "MQTT_USERNAME": name, "MQTT_PASSWORD": password, "WINDROW_GATEWAY_SECRET": self.secret,
               "WINDROW_COMMAND_KEY": key,
               "OTEL_SDK_DISABLED": "true", "PYTHONUNBUFFERED": "1"}
        return cmd, env

    # --- supervision
    def start(self) -> None:
        self._thread = threading.Thread(target=write_guard.machine_target("device", self._supervise), name="windrow", daemon=True)
        self._thread.start()
        threading.Thread(target=self._sampling, name="windrow-load", daemon=True).start()

    def _sampling(self) -> None:
        while not self._stop.wait(LOAD_EVERY):
            sample_load(self.app)

    def restart(self) -> None:
        self._kill()
        self.fault = None  # new settings: judged afresh
        self._wake.set()

    def stop(self) -> None:
        self._stop.set()
        self._wake.set()
        self._kill()

    def _kill(self) -> None:
        with self._lock:
            proc = self.proc
        if proc is not None and proc.poll() is None:
            proc.terminate()
            try:
                proc.wait(10)
            except subprocess.TimeoutExpired:
                proc.kill()

    def _supervise(self) -> None:
        backoff = 1.0
        while not self._stop.is_set():
            self._wake.clear()
            cfg = self.settings()
            if not (cfg["enabled"] and installed()):
                self._wake.wait()
                continue
            try:
                cmd, env = self.command(cfg)
                proc = subprocess.Popen(cmd, env=env, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                                        text=True, errors="replace")
            except Exception as exc:  # noqa: BLE001 - say why and try again later
                self.log.append(f"[baler] couldn't start the BACnet driver: {exc}")
                self._wake.wait(backoff)
                backoff = min(backoff * 2, 60.0)
                continue
            self.sent.clear()  # a new driver counts from nothing
            self.cov_polled.clear()
            with self._lock:
                self.proc, self.started_at = proc, time.time()
            self.log.append(f"[baler] started the BACnet driver (pid {proc.pid}) on {cfg['address']}, site {cfg['site']}")
            usage = refusal = ""  # of everything this start prints (a usage alone is longer than the tail shown)
            for line in proc.stdout:  # until it exits
                self.log.append(line.rstrip())
                self.note_cov(line)
                if ": error: " in line:
                    refusal = line
                elif not usage and line.startswith("usage:"):
                    usage = line
            code = proc.wait()
            ran = time.time() - (self.started_at or time.time())
            with self._lock:
                self.proc = None
            self.last_exit = {"code": code, "at": time.time(), "ran_s": round(ran, 1)}
            if self._stop.is_set() or self._wake.is_set():
                continue  # stopped or restarted on purpose
            self.restarts += 1
            found = start_fault(code, cmd, [usage, refusal])
            self.fault = found and {**found, "ran_s": ran, "since": (self.fault or {}).get("since") or time.time()}
            backoff = 1.0 if ran > 60 else min(backoff * 2, 60.0)
            self.log.append(f"[baler] the BACnet driver exited ({code}) after {ran:.0f} s; starting again in {backoff:.0f} s")
            self._wake.wait(backoff)

    def note_cov(self, line: str) -> None:
        """Which objects fell back from change of value to polling: the driver says it in its log only, by object and
        not by device (the page names a point only where one connection has the object)."""
        got = _COV.match(line)
        if got and got["what"] == "subscribed":
            self.cov_polled.pop(got["obj"], None)
        elif got:
            self.cov_polled[got["obj"]] = "refused" if got["what"] == "not available" else "failing"

    def current(self) -> dict | None:
        """Why it can't start, or None. Over once a later start has stayed up: from then it is running, and at
        worst "not answering" (checked here, since a process that stays up tells the supervisor nothing)."""
        fault = self.fault
        if fault and self.running() and time.time() - (self.started_at or 0) > max(QUICK_S, 3 * fault["ran_s"]):
            self.fault = fault = None
        return fault

    def running(self) -> bool:
        with self._lock:
            return self.proc is not None and self.proc.poll() is None

    def whois_wait(self) -> float:
        """Seconds until discovery may run again; 0 means now (and the clock starts)."""
        with self._lock:
            now = time.monotonic()
            last = getattr(self, "_whois_at", None)
            if last is not None and now - last < WHOIS_GAP:
                return WHOIS_GAP - (now - last)
            self._whois_at = now
            return 0.0

    def call(self, method: str, path: str, body: bytes | None = None, timeout: float = 30.0) -> tuple[int, bytes, str]:
        """Windrow's API: (status, body, content type)."""
        if not self.running():
            return 503, json.dumps({"error": "the BACnet driver isn't running: turn BACnet on in Connectors"}).encode(), "application/json"
        req = urllib.request.Request(f"http://127.0.0.1:{self.port}/{path.lstrip('/')}", data=body, method=method,
                                     headers={"X-Gateway-Secret": self.secret, "Content-Type": "application/json"})
        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                return resp.status, resp.read(), resp.headers.get("Content-Type", "application/json")
        except urllib.error.HTTPError as exc:
            return exc.code, exc.read(), exc.headers.get("Content-Type", "application/json")
        except (urllib.error.URLError, TimeoutError, ConnectionError) as exc:
            return 502, json.dumps({"error": f"the BACnet driver didn't answer: {exc}"}).encode(), "application/json"

    def answering(self) -> bool:
        """Running and serving its API: a process that has only just started isn't yet."""
        ok = self.running() and self.call("GET", "status", timeout=3)[0] == 200
        if ok:
            self.fault = None  # it started
        return ok

    def state(self) -> dict:
        cfg = self.settings()
        answering = self.answering()
        fault = self.current()
        return {"installed": installed(), "settings": cfg, "running": answering, "process": self.running(),
                "problem": fault_text(fault) if fault else None,  # why it can't start: the alarm's words too
                "started_at": self.started_at if self.running() else None, "restarts": self.restarts,
                "last_exit": self.last_exit, "cov_polled": dict(self.cov_polled), "log": list(self.log)[-40:],
                "broker": self.app.mqtt is not None}


def connections(app, kind: str = "connections", timeout: float = 30.0) -> list[dict] | None:
    """The driver's connections as it holds them, or None when it can't say."""
    status, data, _ = app.windrow.call("GET", kind, timeout=timeout)
    try:
        got = json.loads(data)
    except ValueError:
        return None
    got = got.get("connections") if isinstance(got, dict) else got
    return got if status == 200 and isinstance(got, list) else None


def sample_load(app) -> None:
    """Keep the driver's own count of what it has sent, to work the rate out from (load)."""
    if not app.windrow.running():
        return
    status, data, _ = app.windrow.call("GET", "status", timeout=2)
    try:
        got = json.loads(data).get("bacnet_requests") if status == 200 else None
    except (ValueError, AttributeError):
        return
    if isinstance(got, dict):
        app.windrow.sent.append((time.time(), got))


def load(app) -> dict | None:
    """What the driver sent over the last ten minutes or since it started: requests a minute, by kind, and the change
    notifications it was sent. For all its devices together: the driver doesn't count by device. None until two
    samples are in."""
    kept = list(app.windrow.sent)
    if len(kept) < 2 or kept[-1][0] - kept[0][0] < 1:
        return None
    (t0, a), (t1, b) = kept[0], kept[-1]
    mins = (t1 - t0) / 60
    by = {k: round((b.get(k, 0) - a.get(k, 0)) / mins, 1) for k in (
        "read_property", "read_property_multiple", "read_priority_array", "subscribe_cov", "cov_notifications")}
    return {"per_minute": round(sum(by.values()), 1), "by": by, "seconds": round(t1 - t0), "at": t1,
            "cov_live": b.get("cov_subscriptions")}


def commands_switched(app, site: str, on: bool, who: str, reason: str, by: dict | None = None) -> dict:
    """The command switch of `site` was set, or this server's connector was moved to `site`. Off: this server also
    stops receiving controllers' alarms, since staying on their lists means writing to them again every hour.
    {"alarms_pending", "alarms"}: whether that is still to be done (None: not this server's to do), and in words.
    What isn't done within ALARMS_S is kept, and tried again at each sweep of the writes (alarms_off_again)."""
    st = app.windrow.settings()
    if site != st["site"] or "changed_at" not in st:  # another connector's switch, or BACnet was never set up here
        return {"alarms_pending": None, "alarms": "This server doesn't run that connector. Receiving controllers' alarms "
                "is turned on and off where it runs: this switch didn't change it."}
    with app.pool.connection() as conn:
        if on:  # unless another admin has turned commands off since: what that asked for stays
            conn.execute("DELETE FROM connector_settings WHERE name = 'alarms_off' AND EXISTS "
                         "(SELECT 1 FROM write_sites WHERE site = ? AND enabled = 1)", (site,))
        else:
            conn.execute("INSERT OR REPLACE INTO connector_settings (name, value, by, ts) VALUES ('alarms_off', ?, ?, ?)",
                         (json.dumps({"reason": reason, "said": []}), who, time.time()))
    if on:
        with app.windrow.changing():  # a sweep under way stops at its next step: nothing is turned off after this answers
            pass
        return {"alarms_pending": False, "alarms": "Turning commands on doesn't start receiving controllers' alarms again."}
    left = _alarms_off(app, by, wait=ALARMS_S)
    return {"alarms_pending": left, "alarms": "The connector didn't confirm that it stopped receiving controllers' alarms: "
            "Baler keeps trying." if left else "This server's connector receives no controller's alarms."}


def alarms_off_again(app) -> None:
    if app.windrow.running():
        _alarms_off(app)


def _alarms_off(app, by: dict | None = None, wait: float = 0.0) -> bool:
    """Turn receiving off on every connection, if that is pending (commands_switched). True: some may be left. Takes
    no longer than ALARMS_S, and no longer than `wait` for a change to a connection under way."""
    w, end = app.windrow, time.monotonic() + ALARMS_S

    def pending():
        """The request, unless commands were turned on since."""
        with app.pool.connection() as conn:
            row = conn.execute("SELECT value, by, ts FROM connector_settings WHERE name = 'alarms_off'").fetchone()
        return row if row and not app.writes.site(w.settings()["site"])["enabled"] else None

    if pending() is None:
        return False
    if not w.alarm_lock.acquire(timeout=wait):
        return True
    try:
        conns = connections(app, timeout=max(0.2, end - time.monotonic()))
        left, row = conns is None, pending()
        # those that failed go last, the latest at the very end: one that never answers doesn't keep the others waiting
        said = json.loads(row[0])["said"] if row else []
        for c in sorted(conns or [], key=lambda c: said.index(c["id"]) if c["id"] in said else -1):
            if not c.get("forward_alarms"):
                continue
            row, rest = pending(), end - time.monotonic()
            if row is None:
                return False
            if rest <= 0:
                return True
            status, _, _ = w.call("PATCH", f"connections/{c['id']}", b'{"forward_alarms": false}', timeout=rest)
            asked, ok = json.loads(row[0]), status < 400
            if ok or c["id"] not in asked["said"]:  # a failure is said once, not at every sweep
                app.writes.audit(row[1], "receive alarms", _equip_of(c), value="off", reason=asked["reason"], ok=ok,
                                 error=None if ok else "the driver didn't answer; it is tried again" if status in (502, 503)
                                 else "the driver refused; it is tried again", by=by)
            if not ok:
                left = True
                with app.pool.connection() as conn:
                    conn.execute("UPDATE connector_settings SET value = ? WHERE name = 'alarms_off' AND ts = ?",
                                 (json.dumps({**asked, "said": [i for i in asked["said"] if i != c["id"]] + [c["id"]]}), row[2]))
                if status in (502, 503):
                    return True  # not answering: the others would only wait as long
        if not left:
            with app.pool.connection() as conn:
                conn.execute("DELETE FROM connector_settings WHERE name = 'alarms_off'")
        return left
    finally:
        w.alarm_lock.release()


def _retry(app, cid: str):
    """(the connections, the driver's answer or None): an unchanged edit restarts the connection's reads and clears its
    failure count (Windrow's update_connection)."""
    conns = connections(app)
    conn = next((c for c in conns or [] if c.get("id") == cid), None)
    return conns, conn and app.windrow.call("PATCH", f"connections/{cid}", json.dumps(
        {"poll_interval": conn.get("poll_interval")}).encode())


def _equip_of(conn: dict) -> str:
    from baler import ingest

    return str(ingest.topic_prefix_to_equip_uri(str(conn.get("topic_prefix") or "")))


def _placed(app, rows: list[dict]) -> list[dict]:
    """The audit's rows with the `equip` and the `site` each is about, by name, as the model has them now; None where
    a row is about no equipment (a search, a setting)."""
    import openhay as oh

    from baler import haystack_api as ha

    def read(refs):
        refs = sorted(set(refs))
        return dict(zip(refs, app.backend.read_ids([oh.Ref(x) for x in refs]))) if refs else {}

    def ref_of(r):
        detail = r["detail"] if isinstance(r["detail"], dict) else {}
        t = str(detail.get("topic_prefix") or r["target"] or "")
        return ha.uri_to_ref(t if t.startswith("urn:") else _equip_of({"topic_prefix": t})) if "/" in t else None

    refs = [ref_of(r) for r in rows]
    equips = read(x for x in refs if x)
    on = {k: str(e["siteRef"].id) for k, e in equips.items() if e and isinstance(e.get("siteRef"), oh.Ref)}
    sites = read(on.values())
    return [{**r, "equip": (equips.get(x) or {}).get("dis"), "site": (sites.get(on.get(x)) or {}).get("dis")}
            for r, x in zip(rows, refs)]


def notices(app, sites=None) -> list[dict]:
    """What the field connectors aren't doing, for a page that says so: [{"connector", "name", "sites", "state",
    "since", "by"}], empty when all is well. `state`: "stopped_by_hand" (one connection an admin stopped, or BACnet
    turned off), "driver_missing" (BACnet is on, the driver isn't installed), "driver_not_running". `sites`: the
    URIs of the sites it feeds; given a list of sites, only what feeds those, only those named, and not who
    stopped it. Asks the driver nothing. A stopped connection is listed until one is made there again or its equipment is deleted."""
    import openhay as oh

    from baler import haystack_api as ha
    from baler.single.access import to_uri

    def feeds(recs):
        return sorted({ha.ref_to_uri(r["siteRef"].id) for r in recs if r and isinstance(r.get("siteRef"), oh.Ref)})

    w, st, out = app.windrow, app.windrow.settings(), []
    state = since = by = None
    fault = w.current()
    if not st["enabled"]:
        state, since, by = "stopped_by_hand", st.get("changed_at"), st.get("changed_by")
    elif not installed():
        state = "driver_missing"
    elif fault or not w.running():
        state, since = "driver_not_running", (fault or {}).get("since") or (w.last_exit or {}).get("at")
    if state:
        fed = [r for r in app.backend.read_filter("equip and windrowSite", None)
               if r.get("windrowSite") == st["site"] and r.get("windrowInstance") == INSTANCE]
        if fed or st["enabled"]:  # off and never used isn't stopped
            out.append({"connector": "bacnet", "name": "BACnet", "sites": feeds(fed), "state": state, "since": since, "by": by})
    with app.pool.connection() as conn:
        rows = conn.execute("SELECT prefix, connection, ts, who FROM connector_stopped ORDER BY ts DESC").fetchall()
    recs = app.backend.read_ids([oh.Ref(ha.uri_to_ref(_equip_of({"topic_prefix": r[0]}))) for r in rows]) if rows else []
    out += [{"connector": cid, "name": str(rec.get("dis") or prefix.rsplit("/", 1)[-1]), "sites": feeds([rec]),
             "state": "stopped_by_hand", "since": ts, "by": who} for (prefix, cid, ts, who), rec in zip(rows, recs) if rec]
    if sites is None:
        return out
    want = {to_uri(s) for s in sites}
    return [{**n, "by": None, "sites": [s for s in n["sites"] if s in want]} for n in out if want & set(n["sites"])]


def map_equip(app, req: dict, claims: dict) -> dict:
    """An equip Windrow made onto a site, with a name and a template's equip tags (its
    markers, e.g. ahu): the site link is the one the record editor makes (the site
    hasPart the equip), so the equip's points carry siteRef too. Logged in the equip's
    edit history."""
    import openhay as oh
    from rdflib import URIRef

    from baler import haystack_api as ha
    from baler import record_edit
    from baler.single import edit
    from baler.store import BRICK

    equip, site = edit._uri(req.get("equip")), edit._uri(req.get("site"))
    if not equip or not equip.startswith("urn:equip:") or not record_edit.exists(app.store, equip):
        raise ValueError("equip is the id of an equipment")
    recs = app.backend.read_ids([oh.Ref(ha.uri_to_ref(site))]) if site else [None]
    if not recs or recs[0] is None or "site" not in recs[0]:
        raise ValueError("site is the id of a site")
    body: dict = {}
    if str(req.get("dis") or "").strip():
        body["dis"] = str(req["dis"]).strip()
    if req.get("template"):
        tpl = next((t for t in edit.templates(app) if t.get("id") == req["template"]), None)
        if tpl is None:
            raise ValueError(f"no template {req['template']!r}")
        body["set"] = {k: v for k, v in (tpl.get("equip") or {}).items()
                       if k not in ("id", "dis", "siteRef", "equipRef", "equip")}
        marks = edit.command_tags(body["set"])
        if marks:
            raise ValueError(edit.command_refusal(", ".join(marks), f"template {tpl.get('name')!r}: ")
                             + ", not from a template; nothing was changed")
    with edit.lock(app):  # the record lock, as every record write takes
        changed = record_edit.apply_edit(app.store, equip, body) if body else {}
        app.store.update(f"DELETE {{ ?s {sq.iri(BRICK.hasPart)} {sq.iri(equip)} }} WHERE {{ ?s a {sq.iri(BRICK.Site)} ; "
                         f"{sq.iri(BRICK.hasPart)} {sq.iri(equip)} }}")
        app.store.add_many([(URIRef(site), BRICK.hasPart, URIRef(equip))])
        changed["site"] = site
        edit._log(app, equip, "map", claims, changed)
    return {"equip": equip, **changed}


def register(app) -> None:
    from baler.single import access, writes
    from baler.single.app import (
        BadRequest,
        body_length,
        caller,
        json_body,
        require,
        send_json,
    )
    from baler.single.edit import _who

    with app.pool.connection() as conn:
        conn.execute(SCHEMA)
        conn.execute(AUDIT_SCHEMA)
        conn.execute(STOPPED_SCHEMA)
    app.windrow = Windrow(app)

    def audit(who, action, target, detail=None, ok=True, error=None) -> None:
        text = None if detail is None else json.dumps(detail, default=str)[:4000]
        with app.pool.connection() as conn:
            conn.execute("INSERT INTO connector_audit (ts, who, action, target, detail, ok, error) VALUES (?,?,?,?,?,?,?)",
                         (time.time(), who, action, target, text, int(bool(ok)), error))

    def guard(h, role, action, target, detail=None):
        """require(), with a refused attempt by a signed-in user audited."""
        claims = caller(h, app)
        got = require(h, app, role)
        if got is None and claims is not None:
            audit(_who(app, claims), action, target, detail, ok=False,
                  error="admins only" if role == "admin" else "operators and admins only")
        return got

    @app.route("GET", "/connectors")
    def get_state(h, app, path, query, body):
        claims = require(h, app, "operator")
        if not claims:
            return
        st = app.windrow.state()
        if app.mqtt is not None and claims.get("role") == "admin":
            # messages the broker's ingest refused, by device account (baler.single.mqtt): every site's account
            # names, so admins only
            st["brokerRefused"] = dict(app.mqtt.refused)
        st["commands"] = app.writes.described(st["settings"]["site"], access.scope(app, claims))  # the switch this Windrow's devices follow
        st["load"] = load(app)
        try:
            st["interfaces"] = interfaces()
        except Exception as exc:  # noqa: BLE001 - psutil missing or refused
            st["interfaces"], st["interfaces_error"] = [], str(exc)
        send_json(h, 200, st)

    @app.route("POST", "/connectors/bacnet")
    def post_settings(h, app, path, query, body):
        try:
            req = json_body(h)
        except ValueError as exc:  # bad JSON, or too large: refused below, once we know who sent it
            req = exc
        claims = guard(h, "admin", "settings", "bacnet", None if isinstance(req, Exception) else req)
        if not claims:
            return
        who, before = _who(app, claims), {k: v for k, v in app.windrow.settings().items() if k in DEFAULTS}
        try:
            if isinstance(req, ValueError):
                raise TypeError(str(req))
            if not isinstance(req, dict):
                raise TypeError("send a JSON object")
            out = app.windrow.save(req, who)
        except (ValueError, TypeError) as exc:
            audit(who, "settings", "bacnet", req if isinstance(req, (dict, list)) else None, ok=False, error=str(exc))
            send_json(h, 400, {"error": str(exc)})
            return
        audit(who, "settings", "bacnet", {"before": before, "after": {k: v for k, v in out.items() if k in DEFAULTS}})
        if out["site"] != before["site"]:  # its connections now follow the new site's command switch
            out |= commands_switched(app, out["site"], app.writes.site(out["site"])["enabled"], who,
                                     f"the connector was moved to site {out['site']}, where commands are off",
                                     writes.actor(app, claims, h))
        send_json(h, 200, out)

    def proxy(h, app, path, query, body, method):
        sub = path[len("/connectors/bacnet/api/"):]
        role = allowed(method, sub)
        if role is None:
            h._baler_claims = caller(h, app)  # who asked: the refusal is audited (app._note_refusal)
            send_json(h, 404 if method == "GET" else 403,
                      {"error": f"{method} /{sub} isn't available through Baler"
                                + (" (commands go through Baler's guarded writes)" if sub.startswith("write") else "")})
            return
        length = body_length(h)  # a BadRequest (400/413) for a bad or oversized Content-Length
        raw = h.rfile.read(length) if length else None
        change = method != "GET"
        try:
            detail = json.loads(raw) if raw and raw.strip() else None
        except ValueError:
            detail = BadRequest("the request body isn't valid JSON")
        if detail is not None and not isinstance(detail, (dict, BadRequest)):
            detail = BadRequest("the request body must be a JSON object ({...})")
        action = f"{method} {sub}"
        bad = detail if isinstance(detail, BadRequest) else None
        if bad is not None:
            detail = raw[:200].decode("utf-8", "replace")
        claims = guard(h, role, action, sub, detail) if change else require(h, app, role)
        if not claims:
            return
        if bad is not None:  # Windrow's API takes JSON objects: refused here, and audited, not forwarded
            audit(_who(app, claims), action, sub, detail, ok=False, error=str(bad))
            send_json(h, 400, {"error": str(bad)})
            return
        who = _who(app, claims)
        if method == "POST" and sub.split("/")[0] == "discover" and app.windrow.running():
            wait = app.windrow.whois_wait()
            if wait:
                audit(who, action, sub, detail, ok=False, error=f"rate limited: {wait:.0f} s to wait")
                send_json(h, 429, {"error": f"discovery was run less than {WHOIS_GAP:.0f} s ago; slow devices behind "
                                            f"a router need the network quiet: try again in {wait:.0f} s",
                                   "retry_after": round(wait)}, {"Retry-After": str(max(1, round(wait)))})
                return
        # receiving a controller's alarms writes to it (its notification classes' recipient lists), so it needs what
        # a command needs: the site's switch, a reason, and the write audit. So does moving a connection that receives
        # them: the driver then registers at the new address (device_name: at whatever address that name turns up).
        # Any other edit renews what is there. Turning it off again is never refused.
        parts, body = sub.strip("/").split("/"), detail if isinstance(detail, dict) else {}
        # one at a time with turning alarms off (_alarms_off): what the gate saw still holds when the driver is told
        with app.windrow.changing() if change and parts[0] == "connections" else contextlib.nullcontext(True) as ours:
            if not ours:
                audit(who, action, sub, detail, ok=False, error=BUSY)
                send_json(h, 503, {"error": BUSY})
                return
            want = body.get("forward_alarms")
            moves = method == "PATCH" and want is not False and bool({"device_address", "device_name"} & set(body))
            kind = "/".join(parts[:-1])
            held, alarms, reason = None, None, str(body.get("reason") or "").strip()
            if kind in ("connections", "modbus/connections") and (method == "DELETE" or moves or want is not None or "points" in body):
                have = connections(app, kind)
                held = next((c for c in have or [] if c.get("id") == parts[-1]), None)
                if held is None and method == "PATCH":  # not known what it does now: not changed blind
                    code, why = (503, "the driver didn't say what this connection is set to, so it isn't changed: try again") \
                        if have is None else (404, "no connection with that id")
                    audit(who, action, sub, detail, ok=False, error=why)
                    send_json(h, code, {"error": why})
                    return
            receives = bool(held and held.get("forward_alarms"))
            by = writes.actor(app, claims, h)
            target = _equip_of(held or body) if held or body.get("topic_prefix") else sub
            if want not in (None, False) or (moves and receives):
                alarms = f"on, at {body['device_address']}" if moves and receives and body.get("device_address") else "on"
                st = app.writes.site(app.windrow.settings()["site"])
                why = ("commands are switched off on this server (BALER_WRITES=off)" if st["hard_off"] else
                       "commands are off here: an admin turns them on first" if not st["enabled"] else
                       "say why (reason): it goes in the write audit" if not reason else
                       "a real reason is asked for here: a few words on what and why (at least 10 characters)"
                       if st["require_reason"] and not writes.real_reason(reason) else None)
                if why:
                    why = f"receiving the controller's alarms changes the controller, and {why}"
                    code = 403 if not st["enabled"] else 400
                    app.writes.audit(who, "refused", target, value="receive alarms", reason=reason or None, ok=False, error=why, by=by)
                    audit(who, action, sub, detail, ok=False, error=why)
                    send_json(h, code, {"error": why})
                    return
            elif receives and (want is False or method == "DELETE"):
                alarms = "off"
            if "reason" in body and "connections" in parts:  # Baler's, not Windrow's
                raw = json.dumps({k: v for k, v in body.items() if k != "reason"}).encode()
            qs = urllib.parse.urlencode(query, doseq=True)
            status, data, ctype = app.windrow.call(method, sub + (f"?{qs}" if qs else ""), raw,
                                                   timeout=120 if sub in ("discover", "learn") else 30)
            if change:
                err = None
                if status >= 400:
                    try:
                        err = str(json.loads(data).get("error") or status)
                    except (ValueError, AttributeError):
                        err = str(status)
                # which connection, by its equipment's topic: its id says nothing once it is gone (#506)
                audit(who, action, (held or body).get("topic_prefix") or sub, detail, ok=status < 400, error=err)
                if alarms:
                    app.writes.audit(who, "receive alarms", target, value=alarms, reason=reason or None, ok=status < 400,
                                     error=err, by=by)
                if status < 400 and method == "DELETE" and held and held.get("topic_prefix"):
                    with app.pool.connection() as conn:
                        conn.execute("INSERT OR REPLACE INTO connector_stopped (prefix, connection, ts, who) VALUES (?,?,?,?)",
                                     (held["topic_prefix"].rstrip("/"), held["id"], time.time(), who))
                elif status < 400 and method != "DELETE" and body.get("topic_prefix"):
                    with app.pool.connection() as conn:
                        conn.execute("DELETE FROM connector_stopped WHERE prefix = ?", (str(body["topic_prefix"]).rstrip("/"),))
        h.send_response(status)
        h.send_header("Content-Type", ctype)
        h.send_header("Content-Length", str(len(data)))
        h.send_header("Cache-Control", "no-store")
        h.end_headers()
        h.wfile.write(data)

    for m in ("GET", "POST", "PATCH", "DELETE"):
        # the router answers only the allow-list's paths (and /write, to say where commands go);
        # proxy() checks the same list again
        pats = ["/connectors/bacnet/api/" + pat.replace("*", "{id}") for mm, pat, _ in _ALLOWED if mm == m]
        pats += [] if m == "GET" else ["/connectors/bacnet/api/write(/.*)?"]
        app.route(m, "/connectors/bacnet/api/", *pats)(lambda h, a, p, q, b, m=m: proxy(h, a, p, q, b, m))

    @app.route("POST", "/connectors/bacnet/retry/", "/connectors/bacnet/retry/{id}")
    def post_retry(h, app, path, query, body):
        cid = path.rstrip("/").rsplit("/", 1)[1]
        claims = guard(h, "operator", "retry", cid)
        if not claims:
            return
        with app.windrow.changing() as ours:
            conns, answer = _retry(app, cid) if ours else (None, None)
        if not ours:
            audit(_who(app, claims), "retry", cid, None, ok=False, error=BUSY)
            send_json(h, 503, {"error": BUSY})
            return
        conn = next((c for c in conns or [] if c.get("id") == cid), None)
        if conn is None:
            send_json(h, 503 if conns is None else 404,
                      {"error": "the BACnet driver isn't running" if conns is None else "no connection with that id"})
            return
        status, data, _ = answer
        audit(_who(app, claims), "retry", conn.get("topic_prefix") or cid, None, ok=status < 400,
              error=None if status < 400 else data[:200].decode("utf-8", "replace"))
        send_json(h, 200 if status < 400 else 502, {"ok": status < 400, "id": cid}
                  if status < 400 else {"error": "the BACnet driver refused the retry: " + data[:200].decode("utf-8", "replace")})

    @app.route("GET", "/connectors/audit")
    def get_audit(h, app, path, query, body):
        if not require(h, app, "operator"):
            return
        try:
            limit = min(500, max(1, int((query.get("limit") or ["50"])[0])))
        except ValueError:
            limit = 50
        with app.pool.connection() as conn:
            rows = conn.execute("SELECT ts, who, action, target, detail, ok, error FROM connector_audit "
                                "ORDER BY id DESC LIMIT ?", (limit,)).fetchall()
        out = []
        for r in rows:
            try:
                detail = json.loads(r[4]) if r[4] and r[4][:1] in "{[" else r[4]
            except ValueError:  # cut at 4000 characters when it was kept
                detail = r[4]
            out.append({"ts": r[0], "who": r[1], "action": r[2], "target": r[3], "detail": detail, "ok": bool(r[5]),
                        "error": r[6]})
        send_json(h, 200, {"rows": _placed(app, out)})

    @app.route("POST", "/connectors/map")
    def post_map(h, app, path, query, body):
        claims = require(h, app, "operator")
        if not claims:
            return
        try:
            req = json_body(h)
            if not isinstance(req, dict):
                raise TypeError("send a JSON object")
            out = map_equip(app, req, claims)
            audit(_who(app, claims), "map", out["equip"], req)
            send_json(h, 200, out)
        except (ValueError, TypeError, KeyError) as exc:
            send_json(h, 400, {"error": str(exc)})
