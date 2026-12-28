"""
Who may call single-node Baler, without a gateway: haystack_api.PgAccounts'
interface over SQLite, with the JWT verified here in Python (the scale
profile does it in nginx).

One install is one organisation. Admins manage users through /auth/users
(app.py); every change ends that user's earlier sessions (revoked). Passwords use
Baler's own hash (`salt$PBKDF2-SHA256`, auth.hash_password), so SCRAM
works exactly as in the scale profile and a user table can move between
profiles.
"""

from __future__ import annotations

import functools
import ipaddress
import json
import math
import os
import re
import secrets
import time
import uuid
from contextlib import contextmanager
from datetime import datetime, timezone

import jwt as pyjwt

from baler import auth
from baler.scope import _BEARER, EVERYTHING, claims_from_header
from baler.single import db, passwords
from baler.single.throttle import KEEP, WHO, Throttle

ORG_ID = "single"
ROLES = ("admin", "operator", "viewer", "device")
KEY_ROLES = ("admin", "operator", "viewer")
# `device`: an MQTT publisher (Windrow, a gateway). Its password connects to
# the broker and nothing else: no UI or API login, so a password read off the
# building network is not a login to Baler (baler.single.mqtt).
DEVICE = "device"
# the site part of a device account's name (after "@"): one MQTT topic level, no wildcards (mqtt.TopicAcl)
DEVICE_SITE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]*")


def ensure_jwt_secret(pool) -> None:
    """The install's signing key, kept in the database so a copied data
    directory keeps its sessions valid; exported for auth.issue_session_token."""
    if os.environ.get("BALER_JWT_SECRET"):
        return
    with pool.connection() as conn:
        row = conn.execute("SELECT v FROM meta WHERE k = 'jwt_secret'").fetchone()
        if row is None:
            secret = secrets.token_hex(32)
            conn.execute("INSERT OR IGNORE INTO meta (k, v) VALUES ('jwt_secret', ?)", (secret,))
            row = conn.execute("SELECT v FROM meta WHERE k = 'jwt_secret'").fetchone()
    os.environ["BALER_JWT_SECRET"] = row[0]


def _user(row) -> dict | None:
    if row is None:
        return None
    uid, org, email, ph, role, dis, created, disabled, must_change, sites, code = row
    return {"id": uid, "org_id": org, "email": email, "password_hash": ph, "role": role,
            "display_name": dis, "created_at": created, "disabled": bool(disabled),
            "must_change": bool(must_change), "sites": _sites(sites), "code": bool(code)}


def _sites(raw) -> list | None:
    if raw is None:
        return None
    try:
        got = json.loads(raw)
    except ValueError:
        return []
    return got if isinstance(got, list) else []


_COLS = "id, org_id, email, password_hash, role, display_name, created_at, disabled, must_change, sites, code"
DEFAULT_KEY_DAYS = 90  # an API key's life when its maker doesn't say (#596)
SOON_S = 14 * 86400  # an API key this close to its end is marked
NEVER = "never"  # what a request sends as `expires_in_days` for a key with no expiry
UNLIMITED_ROLES = ("admin", "device")  # admins see every site; a device's reach is its MQTT name (mqtt.TopicAcl)
RANK = {"viewer": 0, "operator": 1, "admin": 2}
# what a session whose password must be changed first may still do (a one-time password, set by an admin)
MUST_CHANGE_ALLOWED = ("/auth/password", "/auth/me", "/auth/logout")
# a request the browser made by itself (a poll, with nobody at the page for a minute) carries this header. It is
# answered, but is not use: the idle limit runs on. A request without it counts, so a script's or a Haystack client's do
BACKGROUND = "X-Baler-Background"
LOST_WRITE_MS = 200  # how long a write made while answering a read waits for another writer (_brief_write)
TOUCH_S = 60  # a session's last use is written at most this often: it may end up to a minute early, never late


class LastAdmin(ValueError):
    """A change that would leave the install with no enabled admin: refused, whoever asks."""


def forged(header: str | None) -> bool:
    """A Bearer credential that was never ours: bad signature, garbage, a
    token from elsewhere. An expired one of ours isn't (a browser left open
    after sign-out sends those), nor is a revoked one (still signed by us)."""
    m = _BEARER.match(header or "")
    if not m:
        return bool(header) and header.split(" ", 1)[0].lower() == "bearer"
    try:
        pyjwt.decode(m.group(1), os.environ.get("BALER_JWT_SECRET", ""), algorithms=["HS256"])
    except pyjwt.ExpiredSignatureError:
        return False
    except pyjwt.PyJWTError:
        return True
    return False


EXPIRED_KEY = "this API key has expired: ask an admin for a new one"


def _own_key(header: str | None) -> dict:
    """The claims of an API key of ours (its signature is checked), working or not; else {}."""
    m = _BEARER.match(header or "")
    try:
        got = pyjwt.decode(m.group(1), os.environ.get("BALER_JWT_SECRET", ""), algorithms=["HS256"],
                           options={"verify_exp": False}) if m else {}
    except pyjwt.PyJWTError:
        return {}
    return got if got.get("kind") == "api_key" else {}


def expired_key(header: str | None) -> bool:
    """An API key of ours past its expiry: its holder is told so, not "log in first"."""
    exp = _own_key(header).get("exp")
    return bool(exp) and exp <= time.time()


ACTIVE = "active"


def key_state(role: str, expires_at: float | None, revoked_at: float | None, user_id: str | None,
              user_role: str | None, user_disabled: int | None) -> str:
    """ACTIVE, or why an API key doesn't work, from its row and its user's. The one rule: a request is refused by it
    (SingleAccounts.revoked) and the key list says it (#591). A key made for a user stands only while that user could
    make the same calls themself."""
    if user_id is not None and user_role is None:
        return "not usable: owner removed"
    if revoked_at:
        return "revoked"
    if expires_at and expires_at <= time.time():
        return "expired"
    if user_id is not None and user_disabled:
        return "not usable: owner disabled"
    if user_id is not None and (user_role not in RANK or RANK[user_role] < RANK[role]):
        return "not usable: owner's role is below the key's"
    return ACTIVE


@functools.lru_cache(maxsize=4)
def _trusted(setting: str) -> tuple:
    nets = []
    for part in setting.split(","):
        if part.strip():
            try:
                nets.append(ipaddress.ip_network(part.strip(), strict=False))
            except ValueError:
                print(f"BALER_TRUSTED_PROXIES: '{part.strip()}' isn't an address or network; ignored", flush=True)
    return tuple(nets)


def _is_trusted(addr: str, nets: tuple) -> bool:
    try:
        ip = ipaddress.ip_address(addr.strip().strip("[]"))
    except ValueError:
        return False
    if ip.version == 6 and ip.ipv4_mapped:
        ip = ip.ipv4_mapped
    return any(ip in n for n in nets)


def client_ip(handler) -> str:
    """The client's address: the connecting one, unless that is one of the
    proxies named in BALER_TRUSTED_PROXIES (addresses or networks,
    comma-separated). Then X-Forwarded-For is read from the right, skipping
    trusted proxies, and the first address that isn't one is the client: each
    proxy appends the address it saw, so entries further left are whatever the
    client sent and could be forged. Unset (the default), the header is
    ignored: anyone can send it."""
    addr = getattr(handler, "client_address", None)
    peer = str(addr[0]) if addr else "?"
    nets = _trusted(os.environ.get("BALER_TRUSTED_PROXIES", ""))
    headers = getattr(handler, "headers", None)
    if not nets or headers is None or not _is_trusted(peer, nets):
        return peer
    chain = [a.strip() for v in (headers.get_all("X-Forwarded-For") or []) for a in v.split(",") if a.strip()]
    for hop in reversed(chain):
        if not _is_trusted(hop, nets):
            return hop[:64]
    return chain[0][:64] if chain else peer  # every hop a trusted proxy: the furthest one


# Who changed which account, key or grant (item 8a, part 3) goes in access_audit (db.SCHEMA): before and after,
# newest KEEP rows. Sign-ins, sign-outs and failures are in throttle's auth_audit; this is the administration.
# never in the audit: a hash is a password's stand-in, and the rest is noise in a before/after
_UNAUDITED = frozenset({"password_hash", "jti"})


def _audit_json(v) -> str | None:
    if v is None:
        return None
    if isinstance(v, dict):
        v = {k: x for k, x in v.items() if k not in _UNAUDITED}
    return json.dumps(v, sort_keys=True, default=str)


# a change to stored readings (history._audit_in): the record of what the figures were, kept without limit, as the
# readings themselves are (review 5 of 8d8bd24). The trim drops only the other rows, oldest first, beyond the newest
# KEEP of them. Literal, as in the partial index access_audit_trimmed (db.SCHEMA), so the trim reads that index alone.
READING_EVENTS = ("reading corrected", "reading deleted", "stored readings changed")
_NOT_READING = "event NOT IN ('reading corrected', 'reading deleted', 'stored readings changed')"


def trim_audit(conn) -> None:
    """Bound access_audit: of the rows other than a reading change's, the newest KEEP stay. A reading change's row
    is kept and isn't counted: however many there are, they push no other row out (review 6 of 3e44df3)."""
    conn.execute(f"DELETE FROM access_audit WHERE {_NOT_READING} AND id < (SELECT id FROM access_audit WHERE "
                 f"{_NOT_READING} ORDER BY id DESC LIMIT 1 OFFSET ?)", (KEEP - 1,))


class SingleAccounts:
    def __init__(self, pool):
        self.pool = pool
        self.throttle = Throttle(pool)

    # --- the administration audit
    def record(self, actor: str | None, ip: str | None, event: str, target: str | None,
               before=None, after=None) -> None:
        """One change to an account, key, site scope or grant: who did it from where, and what it was before and
        after (dicts, without password hashes). Bounded like auth_audit (trim_audit), but for reading changes."""
        with self.pool.connection() as conn:
            conn.execute("INSERT INTO access_audit (ts, actor, ip, event, target, before, after) VALUES (?,?,?,?,?,?,?)",
                         (time.time(), actor and actor[:WHO], ip, event, target, _audit_json(before), _audit_json(after)))
            trim_audit(conn)

    def changes(self, limit: int = 200) -> list[dict]:
        with self.pool.connection() as conn:
            rows = conn.execute("SELECT ts, actor, ip, event, target, before, after FROM access_audit"
                                " ORDER BY id DESC LIMIT ?", (limit,)).fetchall()
        return [{"ts": r[0], "actor": r[1], "ip": r[2], "event": r[3], "target": r[4],
                 "before": json.loads(r[5]) if r[5] else None, "after": json.loads(r[6]) if r[6] else None}
                for r in rows]

    # --- users
    def user_count(self) -> int:
        with self.pool.connection() as conn:
            return conn.execute("SELECT count(*) FROM users").fetchone()[0]

    def create_user(self, email: str, password: str, role: str = "admin", display_name: str | None = None,
                    must_change: bool = False, sites: list | None = None) -> dict:
        """`sites`: site URIs (checked by the caller, access.check_sites) a viewer or operator is limited to.
        The code grant starts off, except for an install's first admin (the one who sets the install up, by
        /auth/setup or `create-admin`): there is no one else to give it. `must_change`: as set_password's."""
        if role not in ROLES:
            raise ValueError(f"role must be one of {', '.join(ROLES)}")
        if sites is not None and role in UNLIMITED_ROLES:
            raise ValueError(f"an {role} account isn't limited to sites" if role == "admin"
                             else "a device account isn't limited to sites here: its MQTT name says its site")
        if not isinstance(email, str):
            raise TypeError("email must be an email address")
        email = auth.normalize_email(email)
        if "@" not in email or len(email) > 254:
            raise ValueError("email must be an email address")
        if role == DEVICE and not DEVICE_SITE.fullmatch(email.rsplit("@", 1)[1]):
            raise ValueError("a device account is named <name>@<site>, the site as in its MQTT topics "
                             "(fbf/<site>/...): letters, digits, '.', '_' and '-'")
        display_name = auth.check_display_name(display_name)
        self._check_password(password, email, display_name, role)
        uid = str(uuid.uuid4())
        with self.pool.connection() as conn:
            try:
                conn.execute(f"INSERT INTO users ({_COLS}, password_at) VALUES (?,?,?,?,?,?,?,0,?,?,"
                             " CASE WHEN ? = 'admin' AND NOT EXISTS (SELECT 1 FROM users WHERE role = 'admin') THEN 1 ELSE 0 END,"
                             " ?)",
                             (uid, ORG_ID, email, auth.hash_password(password), role, display_name, time.time(),
                              int(bool(must_change) and role != DEVICE), None if sites is None else json.dumps(sorted(sites)), role,
                              time.time()))
            except Exception as exc:  # sqlite3.IntegrityError: email taken
                raise ValueError(f"{email} already has an account") from exc
        return self.get_user(uid)

    def _sign_in_rules(self) -> dict:
        from baler.single import site_settings

        return site_settings.get(self, "sign_in")

    def _check_password(self, password, email: str, name: str | None, role: str) -> None:
        """The one check of every password set here (baler.single.passwords). A device's is made by a machine: the
        kinds of character an admin asks of people are not asked of it."""
        passwords.check(password, email, name, 1 if role == DEVICE else self._sign_in_rules()["password_kinds"])

    def _password_expired(self, user_id: str) -> bool:
        days = self._sign_in_rules()["password_days"]
        if not days:
            return False
        with self.pool.connection() as conn:
            row = conn.execute("SELECT COALESCE(password_at, created_at) FROM users WHERE id = ?", (user_id,)).fetchone()
        return row is not None and row[0] < time.time() - days * 86400

    def get_user(self, user_id: str) -> dict | None:
        with self.pool.connection() as conn:
            return _user(conn.execute(f"SELECT {_COLS} FROM users WHERE id = ?", (user_id,)).fetchone())

    def get_user_by_email(self, email: str) -> dict | None:
        with self.pool.connection() as conn:
            return _user(conn.execute(f"SELECT {_COLS} FROM users WHERE email = ?",
                                      (auth.normalize_email(email),)).fetchone())

    def list_users(self) -> list[dict]:
        with self.pool.connection() as conn:
            rows = conn.execute(f"SELECT {_COLS} FROM users ORDER BY email").fetchall()
        return [{k: v for k, v in _user(r).items() if k != "password_hash"} for r in rows]

    def login(self, email: str, password: str) -> tuple[str, dict] | None:
        user = self.get_user_by_email(email)
        if user is None or not auth.verify_password(password, user["password_hash"]):
            return None
        return self.issue_session(user)

    def issue_session(self, user: dict) -> tuple[str, dict] | None:
        """A session for a user whose identity has been proved (a password here, or an outside identity
        provider through login_external). None for a disabled or device account."""
        if user is None or user["disabled"] or user["role"] == DEVICE:
            return None
        user = {**user, "must_change": user["must_change"] or self._password_expired(user["id"])}
        return auth.issue_session_token(user, []), user

    def login_external(self, email: str, ip: str | None, how: str) -> tuple[str, dict] | None:
        """The hook for single sign-on (not built yet): an identity provider (OIDC, SAML, a proxy's header)
        has proved who the caller is, and `email` is the address it vouches for. The user must already exist
        here: the identity maps to an account an admin made, with that account's role, sites and grants, and
        disabling it still shuts the door. No password is checked or changed. Audited like a sign-in, with
        `how` naming the provider. Returns (token, user), or None for no such, disabled or device account."""
        user = self.get_user_by_email(email) if isinstance(email, str) else None
        got = self.issue_session(user) if user is not None else None
        if got is None:
            self.throttle.audit("sign-in refused", email if isinstance(email, str) else None, ip,
                                f"{how}: no enabled account for that identity")
            return None
        self.throttle.audit("signed in", user["email"], ip, how)
        return got

    def check_device(self, name: str, password: str) -> bool:
        """MQTT CONNECT: a device account and its password (no session)."""
        user = self.get_user_by_email(name)
        return bool(user and not user["disabled"] and user["role"] == DEVICE
                    and auth.verify_password(password, user["password_hash"]))

    # --- haystack_api's accounts interface
    def claims(self, header: str | None) -> dict | None:
        claims = claims_from_header(header)
        if claims is None or self.revoked(claims):
            return None
        return claims

    # what an unauthenticated Haystack request is told (A5); the scale profile's says "the gateway"
    refusal = ("sign in or send an API key: Authorization: Bearer <token or key>, "
               "or Haystack's own HELLO/SCRAM login")

    def admit(self, handler) -> bool:
        """Haystack requests: a login step, or a valid unrevoked token."""
        header = handler.headers.get("Authorization", "")
        scheme = header.split(" ", 1)[0].upper()
        if scheme in ("HELLO", "SCRAM"):
            return True
        claims = self.claims(header)
        if claims is not None:
            self.touch(claims, handler)
            return True
        handler.refused_because = EXPIRED_KEY if expired_key(header) else None
        self.note_bad_token(handler)
        return False

    # --- sessions: idle ones end, and an admin can end any (#597)
    @contextmanager
    def _brief_write(self):
        """The connection, for a write made while answering a read: it waits LOST_WRITE_MS for another writer, not
        the usual 30 s, and one that can't be made is dropped, so it neither fails nor holds up the request."""
        with self.throttle.writing(LOST_WRITE_MS) as conn:
            try:
                yield conn
            except Exception as exc:
                if not db.failed(exc):
                    raise
                print(f"sessions: not recorded this time: {exc}", flush=True)

    def touch(self, claims: dict, handler) -> None:
        """This session was used now, from here. Not for an API key. A request marked BACKGROUND is not use: it only
        puts a session not listed yet in the list, as last used when it signed in. One lost (_brief_write) is made
        by the next request."""
        jti, now = claims.get("jti"), time.time()
        if claims.get("kind") == "api_key" or not jti:
            return
        started, background = float(claims.get("iat") or now), bool(handler.headers.get(BACKGROUND))
        with self._brief_write() as conn:
            row = conn.execute("SELECT seen FROM sessions WHERE jti = ?", (jti,)).fetchone()
            if row is not None and (background or now - row[0] < TOUCH_S):
                return
            conn.execute("INSERT INTO sessions (jti, user_id, started, seen, ip, expires_at) VALUES (?,?,?,?,?,?)"
                         " ON CONFLICT (jti) DO UPDATE SET seen = max(seen, excluded.seen), ip = excluded.ip",
                         (jti, claims.get("sub"), started, started if background else now, client_ip(handler),
                          claims.get("exp")))
            conn.execute("DELETE FROM sessions WHERE expires_at < ?", (int(now),))

    def idle_lapse(self, claims: dict | None) -> int | None:
        """The idle limit in minutes, when this session has gone unused for longer; else None. A session with no
        recorded use is measured from its sign-in."""
        if not claims or claims.get("kind") == "api_key":
            return None
        limit = self._sign_in_rules()["idle_minutes_viewer" if claims.get("role") == "viewer" else "idle_minutes"]
        if not limit:
            return None
        with self.pool.connection() as conn:
            row = conn.execute("SELECT seen FROM sessions WHERE jti = ?", (claims.get("jti"),)).fetchone()
        seen = row[0] if row else float(claims.get("iat") or 0)
        return limit if time.time() - seen > limit * 60 else None

    def sessions(self) -> list[dict]:
        """The sessions that still work, the last used first."""
        with self.pool.connection() as conn:
            rows = conn.execute("SELECT s.jti, u.email, u.role, s.started, s.seen, s.ip FROM sessions s"
                                " JOIN users u ON u.id = s.user_id WHERE s.expires_at > ? AND u.disabled = 0"
                                " AND s.started >= u.tokens_after AND s.jti NOT IN (SELECT jti FROM revoked_tokens)"
                                " ORDER BY s.seen DESC", (int(time.time()),)).fetchall()
        got = [dict(zip(("id", "email", "role", "started", "seen", "ip"), r)) for r in rows]
        return [s for s in got if self.idle_lapse({"role": s["role"], "jti": s["id"]}) is None]

    def end_session(self, session_id: str) -> dict | None:
        """End one session now. Returns what it was, or None when no open session has that id."""
        got = next((s for s in self.sessions() if s["id"] == session_id), None)
        if got is not None:
            with self.pool.connection() as conn:
                exp = conn.execute("SELECT expires_at FROM sessions WHERE jti = ?", (session_id,)).fetchone()
            self.revoke({"jti": session_id, "exp": exp[0] if exp else None})
        return got

    # --- QA A2: failed sign-ins and keys slow down (baler.single.throttle)
    def hold(self, handler, email: str | None = None) -> float:
        """Seconds this caller must wait before trying again; 0 to go ahead.
        Only a guess is held: a sign-in (`email` given, "" included), a
        HELLO/SCRAM step, or a token that was never ours. A refusal is audited."""
        header = handler.headers.get("Authorization") or ""
        guessing = email is not None or header.split(" ", 1)[0].upper() in ("HELLO", "SCRAM") or forged(header)
        if not guessing:
            # a good token goes through from a held address; an expired or revoked one of ours gets its
            # plain 401, so a browser left open after sign-out still shows the sign-in form
            return 0.0
        ip = client_ip(handler)
        if email is not None:
            keys = Throttle.login_keys(ip, email)
        elif forged(header):
            keys = Throttle.token_keys(ip)
        else:  # a SCRAM step: the account isn't in the header, the address is
            keys = Throttle.login_keys(ip, None)
        wait, why = self.throttle.wait_why(keys)
        handler.held_because = why  # the 429 says which count held it (set each time: a kept connection reuses the handler)
        if wait > 0:
            self.throttle.refused(email, ip, why)
            return wait
        time.sleep(self.throttle.slow(email))  # the backstop: an account guessed at from many addresses
        return 0.0

    ip_of = staticmethod(client_ip)

    def note_bad_token(self, handler) -> None:
        header = handler.headers.get("Authorization")
        if forged(header):
            ip = client_ip(handler)
            self.throttle.failed(Throttle.token_keys(ip), "bad token or API key", None, ip,
                                 f"{handler.command} {handler.path.split('?', 1)[0]}")
            return
        jti = _own_key(header).get("jti")  # one of ours that no longer works: who still uses it, and why it is refused
        state = self.api_key_state(jti) if jti else ACTIVE
        if state != ACTIVE:
            self.throttle.audit_repeats("API key refused", self.api_key_label(jti=jti), client_ip(handler), state, quick=True)

    def login_failed(self, email: str, ip: str | None, how: str = "UI sign-in") -> None:
        # the account tried, as typed; a blank one says so (QA regression 6: those rows had no who at all). A disabled
        # account is refused whatever the password, and counted the same: only the audit tells them apart (#599)
        user = self.get_user_by_email(email) if email else None
        event = "account disabled" if user and user["disabled"] else "wrong password"
        self.throttle.failed(Throttle.login_keys(ip, email), event, email or "(no email given)", ip, how)

    def login_ok(self, email: str, ip: str | None, how: str = "UI sign-in") -> None:
        self.throttle.succeeded(email, ip)
        self.throttle.audit("signed in", email, ip, how)

    def must_change_refused(self, email: str, ip: str | None, how: str) -> None:
        """The right password, but one to be replaced first: not a failed guess, and not a sign-in."""
        self.throttle.succeeded(email, ip)
        self.throttle.audit_repeats("password must be changed", email, ip, how, quick=True)

    def lookup(self, email: str):
        user = self.get_user_by_email(email)
        if user is None or user["disabled"] or user["role"] == DEVICE:
            return None, None
        # a one-time or expired password is replaced in the UI first: a Haystack client couldn't. ScramLogin gives
        # this user no session, and says why once the password is proved
        user["must_change"] = user["must_change"] or self._password_expired(user["id"])
        user["needs_second_factor"] = False
        return user, []

    def revoked(self, claims: dict) -> bool:
        jti = claims.get("jti")
        if claims.get("kind") == "api_key":  # good only while its row says so: revoking is immediate
            return self.api_key_state(jti) != ACTIVE
        with self.pool.connection() as conn:
            # a session stands only while its user does as it said: same role, not disabled, and issued
            # after the last password, role or disabled change. Checked per request (one indexed row),
            # so a demotion or a new password ends every earlier session at once, not at its expiry.
            user = conn.execute("SELECT role, disabled, tokens_after, must_change FROM users WHERE id = ?",
                                (claims.get("sub"),)).fetchone()
            if user is None or user[1] or user[0] != claims.get("role") or float(claims.get("iat") or 0) < user[2]:
                return True
            if user[3] or self._password_expired(claims["sub"]):  # it may only replace it (MUST_CHANGE_ALLOWED)
                claims["must_change"] = True
            if jti and conn.execute("SELECT 1 FROM revoked_tokens WHERE jti = ?", (jti,)).fetchone() is not None:
                return True
            if self.idle_lapse(claims) is None:
                return False
            with self._brief_write():  # ended for good: a longer limit set later doesn't bring it back
                self.revoke(claims)
            return True

    # --- changes that end a user's sessions: the admin routes (/auth/users/<id>), the CLI and tests use these.
    # Each one moves tokens_after, so every session issued before it is refused at its next request (revoked).
    @staticmethod
    def _stamp() -> float:
        # whole milliseconds, rounded down: a token's iat is cut to the millisecond, and a login
        # straight after the change must not land below it
        return math.floor(time.time() * 1000) / 1000

    @staticmethod
    def _last_admin_check(conn, row: dict, role: str, disabled: bool, deleting: bool = False,
                          code: bool | None = None) -> None:
        """Refuse a change that takes the last enabled admin away: a demotion, disabling, or deletion. Or that takes
        the code grant (`code`: as it will be, None for unchanged) from its last holder: only a holder can give it, so
        it would be gone for good. Disabling a holder is let through: any admin can enable them again. Run inside the change's own transaction, so two admins demoting each other can't both get through."""
        was = row["role"] == "admin" and not row["disabled"]
        still = not deleting and role == "admin" and not disabled
        if was and not still:
            others = conn.execute("SELECT count(*) FROM users WHERE role = 'admin' AND disabled = 0 AND id != ?",
                                  (row["id"],)).fetchone()[0]
            if others == 0:
                raise LastAdmin(f"{row['email']} is the last enabled admin: make another user an admin first")
        if row["code"] and (deleting or role != "admin" or code is False) and conn.execute(
                "SELECT 1 FROM users WHERE role = 'admin' AND code = 1 AND disabled = 0 AND id != ?", (row["id"],)).fetchone() is None:
            raise LastAdmin(f"no enabled admin but {row['email']} may save code and use the Console, and only one who may can "
                            "allow it: they allow it for another admin first")

    @staticmethod
    def _sites_known(row: dict, role: str) -> None:
        """Refuse a change to viewer or operator that would give every site unsaid: an admin or a device with no
        stored site list. One with a list, from when they were limited, gets that limit back (#606)."""
        if row["role"] in UNLIMITED_ROLES and role not in UNLIMITED_ROLES and row["sites"] is None:
            raise ValueError(f"say which sites {row['email']} may reach as {role}: send sites with the role")

    def update_user(self, user_id: str, changes: dict) -> tuple[dict, dict] | None:
        """Change a user's role, disabled flag or display name (the admin route's PATCH): all or nothing,
        in one transaction. Returns (before, after) without the password hash, or None when there is no such
        user. Ends the user's earlier sessions. Raises ValueError (LastAdmin included) and TypeError."""
        unknown = set(changes) - self.EDITABLE
        if unknown:
            raise ValueError(f"can't change {', '.join(sorted(unknown))}; can change {', '.join(sorted(self.EDITABLE))}")
        if not changes:
            raise ValueError(f"nothing to change: send any of {', '.join(sorted(self.EDITABLE))}")
        clean = self._clean_changes(changes)
        with self.pool.connection() as conn, conn.transaction():
            row = _user(conn.execute(f"SELECT {_COLS} FROM users WHERE id = ?", (user_id,)).fetchone())
            if row is None:
                return None
            before = self._public(conn, row)
            role = clean.get("role", row["role"])
            disabled = clean.get("disabled", row["disabled"])
            self._last_admin_check(conn, row, role, disabled, code=clean.get("code"))
            if role in UNLIMITED_ROLES:
                if clean.get("sites") is not None:
                    raise ValueError("an admin isn't limited to sites" if role == "admin"
                                     else "a device account isn't limited to sites here: its MQTT name says its site")
                # a stored list stays, unread while they are an admin or a device: changed back, they are as limited
            elif "sites" not in clean:
                self._sites_known(row, role)
            if row["role"] == DEVICE and role != DEVICE:
                clean["must_change"] = True  # an admin set it, for a machine: a person signing in chooses their own
            if clean.get("code") and role != "admin":
                raise ValueError("the code grant is for admins: make them an admin first")
            if role != "admin" and row["code"]:
                clean["code"] = False  # no longer an admin: nor may they save code, if made one again
            if "sites" in clean:
                clean["sites"] = None if clean["sites"] is None else json.dumps(sorted(clean["sites"]))
            sets, args = [], []
            for col, v in clean.items():
                sets.append(f"{col} = ?")
                args.append(int(v) if isinstance(v, bool) else v)
            conn.execute(f"UPDATE users SET {', '.join(sets)}, tokens_after = ? WHERE id = ?",
                         (*args, self._stamp(), user_id))
            after = self._public(conn, _user(conn.execute(f"SELECT {_COLS} FROM users WHERE id = ?",
                                                          (user_id,)).fetchone()))
        return before, after

    EDITABLE = frozenset({"role", "disabled", "display_name", "sites", "code"})

    def _clean_changes(self, changes: dict) -> dict:
        clean = {}
        if "role" in changes:
            if changes["role"] not in ROLES:
                raise ValueError(f"role must be one of {', '.join(ROLES)}")
            clean["role"] = changes["role"]
        if "disabled" in changes:
            if not isinstance(changes["disabled"], bool):
                raise ValueError("disabled must be true or false")
            clean["disabled"] = changes["disabled"]
        if "code" in changes:
            if not isinstance(changes["code"], bool):
                raise ValueError("code must be true or false")
            clean["code"] = changes["code"]
        if "display_name" in changes:
            clean["display_name"] = auth.check_display_name(changes["display_name"])
        if "sites" in changes:  # URIs already checked against the graph by the route (access.check_sites)
            s = changes["sites"]
            if s is not None and not (isinstance(s, list) and all(isinstance(x, str) for x in s)):
                raise ValueError("sites must be a list of site ids")
            clean["sites"] = s
        return clean

    def _public(self, conn, row: dict) -> dict:
        return {k: v for k, v in row.items() if k != "password_hash"}

    def _change_user(self, user_id: str, sql: str, args: tuple, role: str | None = None,
                     disabled: bool | None = None) -> bool:
        with self.pool.connection() as conn, conn.transaction():
            row = _user(conn.execute(f"SELECT {_COLS} FROM users WHERE id = ?", (user_id,)).fetchone())
            if row is None:
                return False
            self._last_admin_check(conn, row, row["role"] if role is None else role,
                                   row["disabled"] if disabled is None else disabled)
            if role is not None:
                self._sites_known(row, role)
                if row["role"] == DEVICE and role != DEVICE:
                    sql += ", must_change = 1"  # as update_user's
            conn.execute(f"UPDATE users SET {sql}, tokens_after = ? WHERE id = ?", (*args, self._stamp(), user_id))
            return True

    def set_password(self, user_id: str, password: str, must_change: bool = False) -> bool:
        """A new password. `must_change`: one an admin made or typed for someone else, which its user must replace
        (POST /auth/password) before the session it opens can do anything else. Never a device's: it opens none."""
        user = self.get_user(user_id)
        if user is None:
            return False
        self._check_password(password, user["email"], user["display_name"], user["role"])
        return self._change_user(user_id, "password_hash = ?, must_change = ?, password_at = ?",
                                 (auth.hash_password(password), int(bool(must_change) and user["role"] != DEVICE), time.time()))

    def change_own_password(self, user_id: str, current: str, new: str) -> bool:
        """The user's own change: the current password, then the new one (which ends the user's other sessions,
        and clears a one-time password). False when the current password is wrong."""
        user = self.get_user(user_id)
        if user is None or not auth.verify_password(current or "", user["password_hash"]):
            return False
        if new == current:
            raise ValueError("the new password must differ from the current one")
        return self.set_password(user_id, new)

    def set_role(self, user_id: str, role: str) -> bool:
        if role not in ROLES:
            raise ValueError(f"role must be one of {', '.join(ROLES)}")
        return self._change_user(user_id, "role = ?, code = CASE WHEN ? = 'admin' THEN code ELSE 0 END", (role, role),
                                 role=role)

    def set_disabled(self, user_id: str, disabled: bool) -> bool:
        return self._change_user(user_id, "disabled = ?", (int(bool(disabled)),), disabled=bool(disabled))

    def delete_user(self, user_id: str) -> dict | None:
        """Remove a user (never the last enabled admin). Its sessions end with its row; the API keys made for
        it are revoked. Returns what it was, without the password hash, or None."""
        with self.pool.connection() as conn, conn.transaction():
            row = _user(conn.execute(f"SELECT {_COLS} FROM users WHERE id = ?", (user_id,)).fetchone())
            if row is None:
                return None
            self._last_admin_check(conn, row, row["role"], row["disabled"], deleting=True)
            before = self._public(conn, row)
            conn.execute("DELETE FROM users WHERE id = ?", (user_id,))
            conn.execute("UPDATE api_keys SET revoked_at = ? WHERE user_id = ? AND revoked_at IS NULL",
                         (time.time(), user_id))
        return before

    # --- API keys: for unattended clients (the Haxall extension, scripts, Grafana), which a
    # 12-hour session would cut off overnight. The scale profile's model (auth.issue_api_key_token):
    # a signed token of kind api_key, shown once and never stored; the row keeps its jti.
    def create_api_key(self, name: str, role: str, created_by: str | None = None,
                       expires_in_days: float | str = DEFAULT_KEY_DAYS, user_id: str | None = None,
                       sites: list | None = None) -> tuple[str, dict]:
        """`expires_in_days`: a number, or NEVER. `user_id`: the user the key is for. It then never reaches more than
        that user's sites (looked up at each request), and is good only while the user is enabled with at least the
        key's role. `sites`: the site URIs it is given (checked by the caller, access.sites_to_give), None for every
        site its user has now, or with no user every site; what it is given is kept with the key (#596)."""
        name = (name or "").strip()
        if not name or len(name) > 100:
            raise ValueError("a key needs a name (up to 100 characters)")
        if role not in KEY_ROLES:
            raise ValueError(f"role must be one of {', '.join(KEY_ROLES)}")
        try:
            days = None if expires_in_days == NEVER else float(expires_in_days)
        except (TypeError, ValueError):
            days = 0.0
        if days is not None and not 0 < days <= 3650:
            raise ValueError(f'expires_in_days must be between 0 and 3650, or "{NEVER}"')
        if sites is not None and role == "admin":
            raise ValueError("an admin key reaches every site: choose viewer or operator to limit it to some")
        if user_id is not None:
            owner = self.get_user(user_id) if isinstance(user_id, str) else None
            if owner is None or owner["role"] == DEVICE:
                raise ValueError("user: no such user (a key is for a person's account, not a device)")
            if RANK[role] > RANK[owner["role"]]:
                raise ValueError(f"a key for {owner['email']} can't have more than their role ({owner['role']})")
            if owner["role"] not in UNLIMITED_ROLES and owner["sites"] is not None:  # an admin's stored list is not read
                if set(sites or ()) - set(owner["sites"]):
                    raise ValueError(f"a key for {owner['email']} can't reach a site they can't")
                sites = owner["sites"] if sites is None else sites
        kid, jti, now = str(uuid.uuid4()), uuid.uuid4().hex, time.time()
        exp = int(now + days * 86400) if days else None
        with self.pool.connection() as conn:
            try:
                conn.execute("INSERT INTO api_keys (id, name, role, jti, created_at, created_by, expires_at, user_id,"
                             " sites) VALUES (?,?,?,?,?,?,?,?,?)", (kid, name, role, jti, now, created_by, exp, user_id,
                                                                    json.dumps("all" if sites is None else sorted(sites))))
            except Exception as exc:  # sqlite3.IntegrityError
                raise ValueError(str(exc)) from exc
        token = auth.issue_api_key_token({"id": kid, "org_id": ORG_ID, "role": role, "site_ids": [], "jti": jti,
                                          "expires_at": datetime.fromtimestamp(exp, timezone.utc) if exp else None})
        return token, next(k for k in self.list_api_keys() if k["id"] == kid)

    def api_key_label(self, key_id: str | None = None, jti: str | None = None) -> str | None:
        """An API key as an audit names it: 'API key "<name>"', and the person it was made for when it was made for
        one. None when no key has that id or jti."""
        with self.pool.connection() as conn:
            row = conn.execute("SELECT k.name, u.email FROM api_keys k LEFT JOIN users u ON u.id = k.user_id "
                               "WHERE k.id = ? OR k.jti = ? LIMIT 1", (key_id or "", jti or "")).fetchone()
        if row is None:
            return None
        return f'API key "{row[0]}"' + (f" ({row[1]})" if row[1] else "")

    def api_key_state(self, jti: str | None) -> str:
        """key_state of the key with this jti; one with no row is revoked."""
        with self.pool.connection() as conn:
            row = conn.execute("SELECT k.role, k.expires_at, k.revoked_at, k.user_id, u.role, u.disabled FROM api_keys k"
                               " LEFT JOIN users u ON u.id = k.user_id WHERE k.jti = ?", (jti,)).fetchone()
        return key_state(*row) if row else "revoked"

    def list_api_keys(self) -> list[dict]:
        """Every key, newest first. `sites`: what it reaches now, "all" or a list of site URIs; `state`: key_state;
        `expires_soon`: it works, and stops within SOON_S."""
        from baler.single.access import EVERY_SITE, key_sites

        def reach(r):
            got = key_sites(r[2], r[9], r[7], r[10], r[11])
            return EVERY_SITE if got is None else list(got)

        with self.pool.connection() as conn:
            rows = conn.execute("SELECT k.id, k.name, k.role, k.created_at, k.created_by, k.expires_at, k.revoked_at,"
                                " k.user_id, u.email, k.sites, u.role, u.sites, u.disabled FROM api_keys k LEFT JOIN users u ON u.id = k.user_id"
                                " ORDER BY k.created_at DESC").fetchall()
        soon = time.time() + SOON_S
        out = [{"id": r[0], "name": r[1], "role": r[2], "created_at": r[3], "created_by": r[4],
                 "expires_at": r[5], "revoked_at": r[6], "user_id": r[7], "user": r[8],
                 "sites": reach(r), "state": key_state(r[2], r[5], r[6], r[7], r[10], r[12])} for r in rows]
        return [{**k, "expires_soon": k["state"] == ACTIVE and bool(k["expires_at"]) and k["expires_at"] < soon} for k in out]

    def revoke_api_key(self, key_id: str) -> bool:
        with self.pool.connection() as conn:
            cur = conn.execute("UPDATE api_keys SET revoked_at = ? WHERE id = ? AND revoked_at IS NULL",
                               (time.time(), key_id))
            return cur.rowcount > 0 or conn.execute("SELECT 1 FROM api_keys WHERE id = ?",
                                                    (key_id,)).fetchone() is not None

    def person_of(self, claims: dict) -> str | None:
        """The id of the user a caller is: their own, or the one an API key was made for (None: made for nobody)."""
        uid = claims.get("sub")
        if claims.get("kind") != "api_key":
            return uid
        with self.pool.connection() as conn:
            got = conn.execute("SELECT user_id FROM api_keys WHERE id = ? AND revoked_at IS NULL", (uid,)).fetchone()
        return got[0] if got else None

    def code_givers(self) -> list[str]:
        """Who can let an admin save code: the enabled admins who may save it themselves, by email."""
        with self.pool.connection() as conn:
            return [r[0] for r in conn.execute("SELECT email FROM users WHERE role = 'admin' AND code = 1 AND disabled = 0"
                                               " ORDER BY email")]

    def may_save_code(self, claims: dict | None) -> bool:
        """Saving calc expressions, rule code, saved functions and jobs, and running code in the Console: an admin with the code grant. An API key
        made for such an admin may; an install-wide key (made for no user) may not, whatever its role."""
        if not claims or claims.get("role") != "admin":
            return False
        uid = self.person_of(claims)
        if uid is None:
            return False
        with self.pool.connection() as conn:
            row = conn.execute("SELECT role, disabled, code FROM users WHERE id = ?", (uid,)).fetchone()
        return row is not None and row[0] == "admin" and not row[1] and bool(row[2])

    # the caller's sites (baler.single.access.scope), set by the App: Haystack reads and writes are limited by it
    scope_of = None

    def session(self, claims: dict | None, op: str):
        if claims and (self.revoked(claims) or claims.get("must_change")):
            return None
        return self.scope_of(claims) if claims and self.scope_of is not None else EVERYTHING

    def revoke(self, claims: dict) -> None:
        jti = claims.get("jti")
        if not jti:
            return
        with self.pool.connection() as conn:
            conn.execute("INSERT OR IGNORE INTO revoked_tokens (jti, expires_at) VALUES (?, ?)",
                         (jti, claims.get("exp")))
            conn.execute("DELETE FROM revoked_tokens WHERE expires_at IS NOT NULL AND expires_at < ?",
                         (int(time.time()),))
