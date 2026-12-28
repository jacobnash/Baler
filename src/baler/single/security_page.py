"""The Security and network page (#553): each control with its value, every port with its direction, every destination
Baler can reach out to with on or off, what is listening and connected now, and where data is stored.

    GET /security        admin
    GET /security.csv    admin: the same, to hand to an assessor

Names, addresses and states only: never a password, key, token or the rest of an address that can hold one.
"""

from __future__ import annotations

import ipaddress
import os
import time
import urllib.parse

REMOTE = ("Baler opens no remote access of its own: it has no supplier login, tunnel or cloud relay, so anyone outside the "
          "building network reaches it only through what your own network lets in.")
BASIS = [
    ("GSA, BMC Systems Security Assessment Process (CIO-IT Security-16-76 Rev 4, March 2024)",
     ("asks for documentation of security settings, and prohibits BACnet multicast across the wide-area network. It applies "
      "to US federal buildings; private owners will differ.")),
    ("NIST SP 800-82 Rev 3, sections 2.3.5 and 5",
     "asks for separate operational and corporate networks with a firewall or DMZ between them."),
    ("US DoD UFC 4-010-06, section 4-4",
     "allows no off-site access except through the site's IT organisation. Confirm the current edition."),
]


def _host(url: str) -> tuple[str, int | None]:
    """The host and port of an address: never its user, password, path or query, which can hold a secret."""
    try:
        u = urllib.parse.urlsplit(url)
        return u.hostname or "", u.port or {"https": 443, "http": 80, "opc.tcp": 4840, "postgresql": 5432, "mysql": 3306}.get(u.scheme)
    except ValueError:
        return "", None


def _yes(on) -> str:
    return "on" if on else "off"


def controls(app) -> list[dict]:
    from baler.single import accounts, audit_log, site_settings, tls, writes

    def setting(k):
        return site_settings.get(app, k)

    s = setting("sign_in")
    users = app.accounts.list_users()
    admins = [u for u in users if u["role"] == "admin" and not u["disabled"]]
    keys = [k for k in app.accounts.list_api_keys() if k["state"] == accounts.ACTIVE]
    cert = tls.info(app.tls["cert"]) if app.tls else None
    commanded = [x["site"] for x in app.writes.sites() if x["enabled"]]
    log = setting("syslog")
    env = os.environ.get
    out = [
        ("Encryption (HTTPS)", f"on, certificate valid until {cert['not_after'][:10]}" if cert else
         "off: this server speaks plain HTTP. Put it behind a proxy that adds HTTPS, or start it with --tls"),
        ("Sign-in: wrong passwords", site_settings._sign_in_rules()[1]),
        ("Sign-in: new passwords", site_settings._sign_in_rules()[0] + (f" It must mix {s['password_kinds']} kinds of character."
                                                                        if s["password_kinds"] > 1 else "")),
        ("Sign-in: password age", f"{s['password_days']} days" if s["password_days"] else "no limit"),
        ("Sign-in: idle sessions end", ", ".join(
            f"{who} after {n} minutes" if n else f"{who} never" for who, n in
            (("admins and operators", s["idle_minutes"]), ("viewers", s["idle_minutes_viewer"])))),
        ("Second factor at sign-in", "not available"),
        ("Message before sign-in", "set" if setting("login_banner") else "none"),
        ("Admins", f"{len(admins)} enabled, {sum(u['code'] for u in admins)} of them may save code"),
        ("API keys", (f"{len(keys)} working, {sum(k['expires_at'] is None for k in keys)} of them never expire, "
                      f"{sum(k['user_id'] is None for k in keys)} made for nobody")),
        ("Open sessions", str(len(app.accounts.sessions()))),
        ("Repair links open", {"network": "on the building's network only", "sign_in": "outside it too, after signing in",
                               "link": "outside it too, for anyone who has the link"}[setting("repair_links")]),
        ("Commands to equipment", "switched off on this server" if writes.hard_off() else
         f"on for connector {', '.join(commanded)}" if commanded else "off"),
        ("Devices sending readings (MQTT)", "off" if app.mqtt is None else
         "no password needed" if app.mqtt_anonymous else "each needs its own account and password"),
        ("Confinement of saved code", {"refuse": "code is refused when a layer is missing", "warn": "a missing layer is logged, and code runs"}
         [setting("code_confinement")]),
        ("Trusted proxies", env("BALER_TRUSTED_PROXIES", "").strip() or "none: a forwarded client address is ignored"),
        ("Other web pages that may call this server", env("BALER_CORS_ORIGINS", "").strip() or "none"),
        ("Audit sent to a log server", f"{log['host']}, port {log['port']}, {log['protocol'].upper()}" if log["host"] else "off"),
    ]
    return [{"name": n, "value": v} for n, v in out] + [
        {"name": "Checked at", "value": audit_log.when(time.time(), audit_log.zone(app))}]


def ports(app, live: list[dict] | None) -> list[dict]:
    """The ports Baler serves, and BACnet's: `now` is whether something of ours is listening on it at this moment."""
    host, port = getattr(app, "http_address", (None, None))[:2]
    cfg = app.windrow.settings()
    bacnet = (cfg["address"] or "").rpartition(":")[2] if ":" in (cfg["address"] or "") else "47808"
    out = [{"name": "Web pages and API" + (" (HTTPS)" if app.tls else " (HTTP)"), "direction": "in", "protocol": "TCP", "port": port,
            "address": host, "on": True, "for": "people's browsers, and programs with an API key"},
           {"name": "MQTT", "direction": "in", "protocol": "TCP", "port": app.mqtt.port if app.mqtt else None,
            "address": app.mqtt.host if app.mqtt else None, "on": app.mqtt is not None, "for": "devices and gateways that send readings"},
           {"name": "BACnet/IP", "direction": "in and out", "protocol": "UDP", "port": int(bacnet) if bacnet.isdigit() else None,
            "address": (cfg["address"] or "").partition("/")[0] or None, "on": bool(cfg["enabled"]),
            "for": "controllers on the equipment network. Keep it inside that network"}]
    heard = {(x["protocol"], x["port"]) for x in live or [] if x["state"] == "listening"}
    for p in out:
        p["now"] = None if live is None else (p["protocol"], p["port"]) in heard
    return out


def live_sockets() -> list[dict] | None:
    """What this server and the programs it runs have open now, from the operating system; None where it won't say."""
    try:
        import psutil

        me, out = psutil.Process(), []
        for proc in [me, *me.children(recursive=True)]:
            try:
                got = proc.net_connections(kind="inet")
            except psutil.NoSuchProcess:
                continue
            for c in got:
                udp = c.type == 2  # SOCK_DGRAM
                if c.status == "LISTEN" or (udp and c.laddr and not c.raddr):
                    out.append({"state": "listening", "protocol": "UDP" if udp else "TCP", "address": c.laddr.ip, "port": c.laddr.port,
                                "remote": None, "remote_port": None})
                elif c.raddr and c.status in ("ESTABLISHED", "NONE"):
                    out.append({"state": "connected", "protocol": "UDP" if udp else "TCP", "address": c.laddr.ip, "port": c.laddr.port,
                                "remote": c.raddr.ip, "remote_port": c.raddr.port})
    except Exception:  # noqa: BLE001 - not allowed, or no such thing here
        return None
    served = {x["port"] for x in out if x["state"] == "listening"}
    rows: dict[tuple, dict] = {}
    for x in out:
        if x["state"] == "connected":
            if ipaddress.ip_address(x["remote"].split("%")[0]).is_loopback:
                continue  # its own parts talking to each other
            x = {**x, "direction": "in" if x["port"] in served else "out"}
            x["port" if x["direction"] == "out" else "remote_port"] = None  # a client's own port says nothing
        key = tuple(sorted((k, str(v)) for k, v in x.items()))
        rows.setdefault(key, {**x, "count": 0})["count"] += 1
    return sorted(rows.values(), key=lambda x: (x["state"] != "listening", x["port"] or 0, x["remote"] or ""))


def destinations(app) -> list[dict]:
    """Everything Baler can call out to, on or off, what for, and what it sends."""
    from baler import mailer
    from baler.single import (
        fieldconn,
        notify,
        site_settings,
        sources,
        system_page,
        weather,
    )

    places = weather.sites(app)
    out = [{"name": "Weather", "host": ", ".join(_host(weather._base(k))[0] for k in ("forecast", "archive")), "port": 443,
            "on": bool(places), "for": "outdoor temperature and humidity",
            "sends": f"the latitude and longitude of {len(places)} site{'' if len(places) == 1 else 's'}"},
           {"name": "Email", "host": os.environ.get("BALER_SMTP_HOST", "").strip() or None,
            "port": os.environ.get("BALER_SMTP_PORT", "").strip() or None, "on": mailer.configured(),
            "for": "alarms, reports and findings sent to people", "sends": "the message, to the addresses people chose"},
           {"name": "Update check", "host": _host(system_page.LATEST)[0], "port": 443, "on": False,
            "for": "the newest release number, only when an admin presses the button on the System page", "sends": "nothing about this server"}]
    for t in notify.targets(app, with_secret=True):
        if t["kind"] == "webhook":
            host, port = _host(t["target"])
            out.append({"name": f"Webhook: {t['name']}", "host": host, "port": port, "on": t["enabled"], "for": "alarm notifications",
                        "sends": "the alarm: its rule, point, message and times"})
    for s in sources.sources(app):
        host, port = _host(s["url"])
        out.append({"name": f"Haystack source: {s['name']}", "host": host, "port": port, "on": s["enabled"],
                    "for": "copying its records and history here", "sends": "a sign-in and read requests"})
    for c in fieldconn.connections(app):
        st = c["settings"]
        host, port = _host(st["url"]) if st.get("url") else (st.get("host") or "", st.get("port"))
        out.append({"name": f"{c['kind'].upper()} connection: {c['name']}", "host": host or "a file on this server", "port": port, "on": c["enabled"],
                    "for": "reading its points", "sends": "read requests"})
    out.append({"name": "Modbus devices", "host": "the devices added on the Connectors page", "port": None,
                "on": bool(app.windrow.settings()["enabled"]), "for": "reading their points, and commands where those are on",
                "sends": "read requests and commands"})
    log = site_settings.get(app, "syslog")
    out.append({"name": "Log server (syslog)", "host": log["host"] or None, "port": log["port"] if log["host"] else None, "on": bool(log["host"]),
                "for": "a copy of the audit", "sends": "each new audit entry, as plain text"})
    return out


def storage(app) -> list[dict]:
    root = str(app.data.resolve())
    return [{"what": "Readings, accounts, settings, findings and the audit", "where": os.path.join(root, "baler.db"),
             "note": "Only the account Baler runs as can read the file. Passwords are kept as salted hashes. The sign-in key and the "
                     "passwords of sources are in it as they are, so protect the disk and every backup."},
            {"what": "Sites, equipment and points", "where": os.path.join(root, "graph"), "note": ""},
            {"what": "The sign-in of each person", "where": "their own browser", "note": "Until they log out, or 12 hours."},
            {"what": "Anything outside this server", "where": "nowhere",
             "note": "Baler keeps no copy anywhere else. What it sends out is in the list of destinations."}]


def state(app) -> dict:
    live = live_sockets()
    return {"remote_access": REMOTE, "controls": controls(app), "ports": ports(app, live), "live": live,
            "destinations": destinations(app), "storage": storage(app), "basis": [{"name": n, "says": t} for n, t in BASIS]}


def register(app) -> None:
    from baler.single.app import require, send_json
    from baler.single.audit_log import send_csv

    @app.route("GET", "/security")
    def read(h, app, path, query, body):
        if require(h, app, "admin"):
            send_json(h, 200, state(app))

    @app.route("GET", "/security.csv")
    def download(h, app, path, query, body):
        if not require(h, app, "admin"):
            return
        s = state(app)
        rows = [["Section", "Item", "Value", "Direction", "Protocol", "Host or address", "Port", "Detail"],
                ["Remote access", "", s["remote_access"]]]
        rows += [["Control", c["name"], c["value"]] for c in s["controls"]]
        rows += [["Port", p["name"], _yes(p["on"]) + {None: "", True: ", listening now", False: ", not listening now"}[p["now"]],
                  p["direction"], p["protocol"], p["address"], p["port"], p["for"]] for p in s["ports"]]
        rows += [["Destination", d["name"], _yes(d["on"]), "out", "TCP" if not d["name"].startswith(("SNMP", "Log")) else "", d["host"], d["port"],
                  f"For {d['for']}. Sends {d['sends']}."] for d in s["destinations"]]
        rows += [["Now", x["state"], x["count"], x.get("direction", "in"), x["protocol"], x["remote"] or x["address"],
                  x["port"] or x["remote_port"], ""] for x in s["live"] or []]
        rows += [["Storage", x["what"], x["where"], "", "", "", "", x["note"]] for x in s["storage"]]
        rows += [["Compared with", b["name"], b["says"]] for b in s["basis"]]
        send_csv(h, "security-and-network.csv", rows)
