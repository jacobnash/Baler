"""Site-wide settings a person changes at run time (QA B3), stored in `site_settings`, each change audited.

    GET /settings        every setting with its value, default and what it does (any signed-in role)
    PATCH /settings      {key: value, ..., reason?} (admin); each change is a row in settings_audit
    GET /settings/audit  who changed what, before and after (admin)

reason_required: for which actions a person must give a reason. The default is on for accepting a calc
version, rolling one back and deleting a calc, which change or remove what was computed. It is off for
rejecting a version and for setting or clearing a parameter override, which are routine tuning; a site can
turn those on too.
"""

from __future__ import annotations

import json
import os
import re
import time

REASON_ACTIONS = ("accept", "rollback", "delete", "reject", "override", "restore", "switch")
DEFAULTS = {"reason_required": {"accept": True, "rollback": True, "delete": True, "reject": False, "override": False,
                                "restore": False, "switch": False},
            "display_units": "IP", "tag_suggestions": False, "code_confinement": "warn",
            "validity": {"floor_minutes": 120, "factor": 3},
            # findings (findings.py). The numbers are ours, not from a standard: each is printed where it is used
            "findings": {"clear_days": 7, "clear_coverage": 0.8, "confirmer_must_differ": False,
                         "comfort_off_by_f": 2.0, "comfort_minutes": 30, "not_reporting_minutes": 120,
                         "link_days": 14, "new_since_days": 30},
            "finding_rules": {}, "repair_links": "network",
            "sign_in": {"password_kinds": 1, "password_days": 0, "idle_minutes": 30, "idle_minutes_viewer": 0},
            "login_banner": "", "syslog": {"host": "", "port": 514, "protocol": "udp"}}
ADMIN_ONLY = ("syslog",)  # the server's own plumbing: not in what a viewer or operator reads of the settings
BANNER_MAX = 2000  # characters
IDLE_MIN = 5  # a session's last use is kept to the minute (accounts.TOUCH_S): a shorter limit would not be one
SIGN_IN_LIMITS = {"password_kinds": (1, 4), "password_days": (0, 3650), "idle_minutes": (0, 720),
                  "idle_minutes_viewer": (0, 720)}  # 720: a sign-in lasts 12 hours at most (auth.SESSION_TTL_SECONDS)
FINDING_LIMITS = {"clear_days": (1, 90), "clear_coverage": (0.1, 1.0), "comfort_off_by_f": (0.5, 20.0),
                  "comfort_minutes": (5, 240), "not_reporting_minutes": (5, 10080), "link_days": (1, 30),
                  "new_since_days": (1, 3650)}
REPAIR_LINKS = ("network", "sign_in", "link")
FINDING_CLASSES = ("safety", "comfort", "energy", "equipment", "data")
DOCS = {"reason_required": "for which calc actions a reason must be given: " + ", ".join(REASON_ACTIONS),
        "display_units": "the unit system KPIs are shown in, SI or IP (°C, m² or °F, ft²); a request's units= "
                         "and area_unit= choose for itself",
        "tag_suggestions": "the tagging workbench's suggestions (experimental, off by default): on, it offers "
                           "equipment, links and point tags worked out from names, each previewed and applied only "
                           "by a person; off, the workbench is the same as without the engine",
        "code_confinement": "what to do when a layer that confines calc, rule, job and tile code (namespace, "
                            "Landlock, environment scrub, private temp dir, audit hook) is unavailable on this node "
                            "(see /health): warn (run, and log which are missing) or refuse (refuse code non-admins "
                            "start, saying which are missing; admins still run). The default comes from "
                            "BALER_CODE_CONFINEMENT, else warn. Not a security boundary either way",
        "findings": "how findings are judged here, every number ours (not from a standard): clear_days and "
                    "clear_coverage, how long and how completely a fixed fault must stay clear (on the day types it "
                    "happened on) before \"verified\" is proposed; confirmer_must_differ, whether the person who "
                    "confirms \"verified\" must differ from the one who reported it fixed; comfort_off_by_f and "
                    "comfort_minutes, a zone that far from its setpoint that long while occupied is \"comfort "
                    "likely\"; not_reporting_minutes, no reading for that long is \"not reporting\"; link_days, how "
                    "long a hand-off link works; new_since_days, how far back a fault opens a finding",
        "finding_rules": "per rule id: {clear_days, clear_coverage, class}, overriding findings for that rule's "
                         "findings (class: " + ", ".join(FINDING_CLASSES) + ")",
        "repair_links": "where the link in a sent finding's email opens: network, on the building's network only; "
                        "sign_in, elsewhere too, once signed in to Baler; link, elsewhere too, for whoever holds the "
                        "link. It applies to links already sent. The last two need the server's public address "
                        "(BALER_PUBLIC_URL); `note` says whether it has one",
        "sign_in": "password_kinds, how many of lower case, upper case, numbers and symbols a new password must mix; "
                   "password_days, how old a password may be before its owner must choose another at sign-in (0: any "
                   "age); idle_minutes, how long an admin's or operator's session lasts without use, and "
                   "idle_minutes_viewer, a viewer's (0: never ended for that, e.g. a wall display's own viewer account; "
                   f"else {IDLE_MIN} to 720). `rules` says what always applies",
        "login_banner": f"text shown above the sign-in form to anyone who opens it, up to {BANNER_MAX} characters; empty: none",
        "syslog": "the log server each new audit entry is sent to: host (empty: none is sent), port, and protocol, udp or "
                  "tcp. Sent as plain text, so only over a network you trust"}


def _sign_in_rules() -> list[str]:
    """What always applies to passwords and sign-ins, in words an admin reads on the Users page (#595)."""
    from baler import auth
    from baler.single import passwords
    from baler.single import throttle as th

    return [f"A new password has {passwords.RULES}. A password already in use is not checked again.",
            (f"After {th.FREE} wrong passwords in a row for one account from one address, or {th.ADDRESS_FREE} from one "
             "address for any accounts, that address must wait before it can try again: 2 seconds, then twice as long "
             f"each time, up to {th.MAX_DELAY / 60:g} minutes. No account is ever locked for good."),
            f"A sign-in lasts {auth.SESSION_TTL_SECONDS // 3600} hours at most, used or not. A page left open and refreshing itself is not use."]


def _validity_doc() -> str:
    from baler.single import validity

    return ("how long a point's reading stands (baler.single.validity), for every rule: by default "
            + validity.allowance_range() + ". `factor` is the multiple and `floor_minutes` the floor. A rule's "
            "parameters validity_floor_minutes and validity_factor (its tuning table), or silent(minutes), set its own")


DOCS["validity"] = _validity_doc()
BASIS = {"validity": "our defaults, not from a standard"}  # a setting whose default is Baler's own choice
CONFINEMENT = ("warn", "refuse")
FROM_ENV = ("code_confinement",)  # whose default an environment variable may set: setting it is always recorded


def default(key: str):
    """A setting's value while it has never been set. code_confinement's comes from BALER_CODE_CONFINEMENT when
    that is set; a value other than warn or refuse is taken as refuse (a typo shouldn't open the door)."""
    if key == "code_confinement":
        env = os.environ.get("BALER_CODE_CONFINEMENT", "").strip().lower()
        if env:
            return env if env in CONFINEMENT else "refuse"
    return DEFAULTS[key]


class SettingError(ValueError):
    pass


def ensure(conn) -> None:
    conn.execute("CREATE TABLE IF NOT EXISTS site_settings (k TEXT PRIMARY KEY, v TEXT NOT NULL, who TEXT, at REAL)")
    conn.execute("CREATE TABLE IF NOT EXISTS settings_audit (id INTEGER PRIMARY KEY, ts REAL NOT NULL, k TEXT NOT NULL, "
                 "before TEXT, after TEXT, who TEXT, reason TEXT)")


def get(app, key: str):
    with app.pool.connection() as conn:
        ensure(conn)
        row = conn.execute("SELECT v FROM site_settings WHERE k = ?", (key,)).fetchone()
    if row is None:
        return default(key)
    v = json.loads(row[0])
    return {**DEFAULTS[key], **v} if isinstance(DEFAULTS[key], dict) else v


def _check(key: str, value):
    if key not in DEFAULTS:
        raise SettingError(f"no setting {key!r}: there are {', '.join(sorted(DEFAULTS))}")
    if key == "reason_required" and (not isinstance(value, dict) or set(value) - set(REASON_ACTIONS)
                                     or not all(isinstance(x, bool) for x in value.values())):
            raise SettingError("reason_required is {action: true or false} for " + ", ".join(REASON_ACTIONS))
    if key == "tag_suggestions" and not isinstance(value, bool):
        raise SettingError("tag_suggestions is true or false")
    if key == "code_confinement" and value not in CONFINEMENT:
        raise SettingError("code_confinement is warn or refuse")
    if key == "repair_links":
        from baler.single import findings_handoff as fh

        if value not in REPAIR_LINKS:
            raise SettingError("repair_links is " + ", ".join(REPAIR_LINKS[:-1]) + " or " + REPAIR_LINKS[-1])
        if value != "network" and not fh.public_address():
            raise SettingError("repair links can't work outside the building's network yet. " + fh.NO_ADDRESS)
    if key == "validity":
        num = lambda x: isinstance(x, (int, float)) and not isinstance(x, bool)
        if (not isinstance(value, dict) or set(value) - {"floor_minutes", "factor"}
                or not all(num(x) for x in value.values())):
            raise SettingError("validity is {floor_minutes: minutes, factor: a number}")
        if not 1 <= value.get("floor_minutes", 120) <= 7 * 24 * 60 or not 1 <= value.get("factor", 3) <= 20:
            raise SettingError("validity: floor_minutes from 1 to 10080, factor from 1 to 20")
    if key == "findings":
        if not isinstance(value, dict) or set(value) - set(DEFAULTS["findings"]):
            raise SettingError("findings is {" + ", ".join(DEFAULTS["findings"]) + "}")
        for k, v in value.items():
            if k == "confirmer_must_differ":
                if not isinstance(v, bool):
                    raise SettingError("findings.confirmer_must_differ is true or false")
            elif isinstance(v, bool) or not isinstance(v, (int, float)) or not FINDING_LIMITS[k][0] <= v <= FINDING_LIMITS[k][1]:
                raise SettingError(f"findings.{k} is a number from {FINDING_LIMITS[k][0]} to {FINDING_LIMITS[k][1]}")
    if key == "finding_rules":
        if not isinstance(value, dict) or len(value) > 1000:
            raise SettingError("finding_rules is {rule id: {clear_days?, clear_coverage?, class?}}")
        for rid, v in value.items():
            if v is None:
                continue  # back to the site's defaults
            if not isinstance(v, dict) or set(v) - {"clear_days", "clear_coverage", "class"}:
                raise SettingError(f"finding_rules.{rid} is {{clear_days?, clear_coverage?, class?}}")
            if "class" in v and v["class"] not in FINDING_CLASSES:
                raise SettingError("class is one of " + ", ".join(FINDING_CLASSES))
            for k in ("clear_days", "clear_coverage"):
                if k in v and (isinstance(v[k], bool) or not isinstance(v[k], (int, float))
                               or not FINDING_LIMITS[k][0] <= v[k] <= FINDING_LIMITS[k][1]):
                    raise SettingError(f"finding_rules.{rid}.{k} is a number from {FINDING_LIMITS[k][0]} to "
                                       f"{FINDING_LIMITS[k][1]}")
    if key == "sign_in":
        if not isinstance(value, dict) or set(value) - set(SIGN_IN_LIMITS):
            raise SettingError("sign_in is {" + ", ".join(SIGN_IN_LIMITS) + "}")
        for k, v in value.items():
            lo, hi = SIGN_IN_LIMITS[k]
            if isinstance(v, bool) or not isinstance(v, int) or not lo <= v <= hi:
                raise SettingError(f"sign_in.{k} is a whole number from {lo} to {hi}")
            if k.startswith("idle_") and 0 < v < IDLE_MIN:
                raise SettingError(f"sign_in.{k} is 0 (never) or at least {IDLE_MIN} minutes")
    if key == "login_banner":
        if not isinstance(value, str) or len(value) > BANNER_MAX:
            raise SettingError(f"login_banner is text, up to {BANNER_MAX} characters")
        value = value.strip()
    if key == "syslog":
        if not isinstance(value, dict) or set(value) - set(DEFAULTS["syslog"]):
            raise SettingError("syslog is {host, port, protocol}")
        host = str(value.get("host", ""))
        labels = host.removesuffix(".").split(".") if host and ":" not in host else []
        if not re.fullmatch(r"[A-Za-z0-9._:-]{0,253}", host) or any(not 0 < len(x) <= 63 for x in labels):
            # #628: an empty or overlong part ("a..b") was kept, and then no entry could be sent
            raise SettingError("syslog.host is a name or an address, like logs.example.com or 10.0.0.5, or empty")
        port = value.get("port", 514)
        if isinstance(port, bool) or not isinstance(port, int) or not 1 <= port <= 65535:
            raise SettingError("syslog.port is a whole number from 1 to 65535")
        if value.get("protocol", "udp") not in ("udp", "tcp"):
            raise SettingError("syslog.protocol is udp or tcp")
    if key == "display_units" and value not in ("SI", "IP"):
        raise SettingError("display_units is SI or IP")
    return value


def put(app, changes: dict, who: str, reason: str | None = None) -> dict:
    changes = {k: _check(k, v) for k, v in changes.items()}
    with app.pool.connection() as conn, conn.transaction():
        ensure(conn)
        for k, v in changes.items():
            row = conn.execute("SELECT v FROM site_settings WHERE k = ?", (k,)).fetchone()
            stored = json.loads(row[0]) if row else None
            now = default(k) if stored is None else ({**DEFAULTS[k], **stored} if isinstance(stored, dict) else stored)
            before = stored and now  # None while it has never been set: the default
            after = {**now, **v} if isinstance(v, dict) else v
            if now == after and not (stored is None and k in FROM_ENV):  # a choice, not the environment's default
                continue
            conn.execute("INSERT OR REPLACE INTO site_settings (k, v, who, at) VALUES (?, ?, ?, ?)",
                         (k, json.dumps(after), who, time.time()))
            conn.execute("INSERT INTO settings_audit (ts, k, before, after, who, reason) VALUES (?, ?, ?, ?, ?, ?)",
                         (time.time(), k, None if before is None else json.dumps(before), json.dumps(after), who,
                          reason))
    return listing(app)


def listing(app) -> list[dict]:
    from baler.single import findings_handoff as fh

    address = fh.public_address()
    note = f"Links in emails start with {address}/." if address else fh.NO_ADDRESS
    return [{"key": k, "value": get(app, k), "default": default(k), "doc": DOCS[k],
             **({"basis": BASIS[k]} if k in BASIS else {}),
             **({"note": note} if k == "repair_links" else {}),
             **({"rules": _sign_in_rules()} if k == "sign_in" else {})} for k in DEFAULTS]


def is_set(app, key: str) -> bool:
    """Whether a person has set `key` (else its default stands)."""
    with app.pool.connection() as conn:
        ensure(conn)
        return conn.execute("SELECT 1 FROM site_settings WHERE k = ?", (key,)).fetchone() is not None


def audit(app, limit: int = 200) -> list[dict]:
    with app.pool.connection() as conn:
        ensure(conn)
        rows = conn.execute("SELECT ts, k, before, after, who, reason FROM settings_audit ORDER BY id DESC LIMIT ?",
                            (limit,)).fetchall()
    return [{"ts": t, "key": k, "before": json.loads(b) if b else None, "after": json.loads(a), "who": w, "reason": r}
            for t, k, b, a, w, r in rows]


def require_reason(app, action: str, reason) -> str | None:
    """The reason, stripped; raises SettingError when this site requires one for `action` and none was given."""
    if reason is not None and not isinstance(reason, str):
        raise SettingError("reason is text, up to 500 characters")
    why = (reason or "").strip()
    if len(why) > 500:
        raise SettingError("reason is text, up to 500 characters")
    if not why and get(app, "reason_required").get(action):
        raise SettingError(f"this site requires a reason to {action}: send reason (setting reason_required)")
    return why or None


def register(app) -> None:
    from baler.single.app import json_body, require, send_json

    @app.route("GET", "/settings")
    def read(h, app, path, query, body):
        claims = require(h, app, "viewer")
        if claims:
            send_json(h, 200, [s for s in listing(app) if claims.get("role") == "admin" or s["key"] not in ADMIN_ONLY])

    @app.route("GET", "/settings/audit")
    def read_audit(h, app, path, query, body):
        if require(h, app, "admin"):
            send_json(h, 200, audit(app))

    @app.route("PATCH", "/settings")
    def write(h, app, path, query, body):
        claims = require(h, app, "admin")
        if not claims:
            return
        req = json_body(h)
        if not isinstance(req, dict) or not req:
            send_json(h, 400, {"error": "send {setting: value, ..., reason?}"})
            return
        why = req.pop("reason", None)
        from baler.single.edit import _who as who_is  # a key by its name, never its id
        who = who_is(app, claims) or claims["sub"]
        try:
            send_json(h, 200, put(app, req, who, why))
        except SettingError as exc:
            send_json(h, 400, {"error": str(exc)})
