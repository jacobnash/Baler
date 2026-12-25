"""Niagara stations through their open routes: oBIX and nhaystack. Standard library only, so the
station owner's read-only check (baler.single.niagara_check) runs from the package alone.

Nothing here has met a real station. Every behaviour is written from public sources and tested
against stand-in servers built from the same sources (tests/niagara_standins.py); the notes, with
file:line references, are in todo/niagara-notes.md. Where a line below says "nhaystack X.java:N" it
is the N4 nhaystack source (github.com/ci-richard-mcelhinney/nhaystack, AFL-3.0, read for behaviour);
"haystack-java X.java:N" is the Haystack client/server library nhaystack bundles
(github.com/skyfoundry/haystack-java, AFL-3.0); "oBIX 1.1 §N" is the OASIS standard.

Three layers:

- Http: one origin, no redirects, cookies kept, every exchange logged (credentials stripped), and a
  Guard that refuses any request that isn't a read: a cap on requests, a minimum gap between them and
  a deadline. The guard decides by what a request *does*, not only by its method: haystack-java turns
  GET query parameters into the request grid (HOp.java:37-40), so `GET /pointWrite?level=..` writes.
- NHaystack: Haystack auth (HELLO, then SCRAM, or HTTP Basic where the station answers HELLO the way
  Niagara does, haystack-java BasicScheme.java:65-93), JSON decoding (haystack-java's v3 string
  encoding and Hayson), read, nav, hisRead and watches.
- Obix: lobby, about, the config and histories trees, history queries and watches.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import http.cookies
import json
import secrets
import time
import urllib.error
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone

from baler.single import tlspin

TIMEOUT = 15.0
MAX_BYTES = 32 * 1024 * 1024

# Haystack ops that only read station data. watchSub/watchPoll/watchUnsub change nothing in the
# station but the watch itself; they are allowed only when the guard says watches may be used.
HAYSTACK_READS = frozenset({"about", "ops", "formats", "read", "nav", "hisRead"})
HAYSTACK_WATCH = frozenset({"watchSub", "watchPoll", "watchUnsub"})
# oBIX ops a reader may POST to (oBIX 1.1 §12.3-12.4 watch ops, §14 history query), and then only where
# they belong: query on an obix:History under histories/, make on the watch service, the others on a
# watch this client made (Obix.invoke). Anything else with a POST, and every PUT and DELETE, is refused
# unless the guard allows the one write a watch needs (its lease, oBIX 1.1 §12.4.5) - never in the
# owner's check.
OBIX_READ_OPS = frozenset({"query"})
OBIX_WATCH_OPS = frozenset({"make", "add", "remove", "pollChanges", "pollRefresh", "delete"})

# nhaystack's own tags (nhaystack TagManager.java:1399-1437, AUTO_GEN_TAGS): a point with nothing
# else was never tagged by anyone; Baler's tag suggestions are offered for it.
NHAYSTACK_AUTO_TAGS = frozenset({
    "axAnnotated", "axHistoryId", "axHistoryRef", "axPointRef", "axType", "axSlotPath", "axStatus",
    "n4HistoryId", "n4SlotPath", "actions", "cur", "curErr", "curStatus", "curVal", "dis", "enum", "equip",
    "his", "hisInterpolate", "id", "kind", "maxVal", "minVal", "navName", "point", "precision", "site", "tz",
    "unit", "writable", "writeErr", "writeLevel", "writeStatus"})


class Refused(RuntimeError):
    """A request the guard will not send (not a read, or not to this station)."""


class Limit(RuntimeError):
    """The request cap or the deadline was reached."""


class AuthFailed(RuntimeError):
    pass


class ServerError(RuntimeError):
    """The station answered with an error (an err grid, an oBIX err, an HTTP error)."""


class Redirected(ServerError):
    """The station answered with a redirect, which is never followed (credentials would go with it)."""


# ------------------------------------------------------------------ the guard and HTTP

@dataclass
class Guard:
    """What may be sent. read_only: only reads (the owner's check: always). watches: the watch ops may
    be used. lease_writes: the one write a connector makes, the lease of a watch it opened itself."""
    read_only: bool = True
    watches: bool = True
    lease_writes: bool = False
    max_requests: int | None = None
    min_gap: float = 0.0
    deadline: float | None = None  # time.monotonic() value
    reserve: int = 4  # of max_requests, kept back for closing watches: the cap is never passed
    sent: int = 0
    refused: list = field(default_factory=list)
    _last: float = 0.0
    closing: bool = False

    def remaining(self) -> float | None:
        return None if self.deadline is None else self.deadline - time.monotonic()

    def admit(self, cleanup: bool = False) -> None:
        """Wait for the rate, then count the request; Limit if the cap or deadline is reached. Ordinary
        requests stop `reserve` short of max_requests; closing a watch may use those last few. Closing may
        go past the deadline (by at most its own timeout), never past the cap."""
        if self.max_requests is not None:
            cap = self.max_requests if cleanup else max(0, self.max_requests - self.reserve)
            if self.sent >= cap:
                raise Limit(f"request cap reached ({self.max_requests} in all, the last {self.reserve} kept for closing watches)")
        left = self.remaining()
        if left is not None and left <= 0 and not cleanup:
            raise Limit("time limit reached")
        wait = self._last + self.min_gap - time.monotonic()
        if wait > 0:
            if left is not None and wait > left and not cleanup:
                raise Limit("time limit reached")
            time.sleep(wait)
        self._last = time.monotonic()
        self.sent += 1

    def refuse(self, why: str):
        self.refused.append(why)
        raise Refused(why)


_SECRET_HEADERS = ("authorization", "cookie", "set-cookie", "authentication-info", "www-authenticate")


def strip_auth(name: str, value: str) -> str:
    """A header as it may be logged: credentials, tokens, SCRAM data and cookie values stripped; the
    scheme and parameter names kept (they are what a protocol question needs)."""
    n = name.lower()
    if n not in _SECRET_HEADERS:
        return value
    if n == "cookie":
        return "; ".join(p.split("=", 1)[0].strip() + "=<stripped>" for p in value.split(";") if p.strip())
    if n == "set-cookie":
        first, _, attrs = value.partition(";")
        return first.split("=", 1)[0].strip() + "=<stripped>" + (";" + attrs if attrs else "")
    scheme, _, rest = value.strip().partition(" ")
    if "=" in scheme:  # no scheme, only parameters (Authentication-Info: authToken=.., hash=.., data=..)
        scheme, rest = "", value.strip()
    if not rest or scheme.lower() in ("basic", "negotiate", "ntlm", "digest") and n == "authorization" or "=" not in rest.rstrip("="):
        return scheme + (" <stripped>" if rest else "")
    keep = ("hash", "realm", "charset")
    parts = []
    for p in rest.split(","):
        k, _, v = p.strip().partition("=")
        parts.append(f"{k}={v}" if k.lower() in keep else f"{k}=<stripped>")
    return (scheme + " " if scheme else "") + ", ".join(parts)


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None  # the 3xx comes back as an HTTPError: logged, never followed with credentials


class Http:
    """Requests to one origin. Every exchange is in `log` (headers stripped of credentials, bodies
    capped at `keep` bytes unless the caller marks the exchange unexpected, which keeps it whole)."""

    def __init__(self, base: str, guard: Guard | None = None, tls_pin: str | None = None, keep: int = 4096,
                 tls_how: str = tlspin.HOW):
        if not base.startswith(("http://", "https://")):
            raise ValueError("the station's address is http(s)://host[:port]")
        p = urllib.parse.urlsplit(base)
        if p.username or p.password:
            raise ValueError("put no user or password in the address")
        self.origin = (p.scheme, p.hostname, p.port)
        self.guard = guard or Guard(read_only=False)
        self.tls_pin, self.keep = tls_pin, keep
        self.cookies: dict[str, str] = {}
        self.auth: str | None = None  # the Authorization header once signed in
        self.log: list[dict] = []
        # verified, or pinned to the fingerprint an admin accepted (baler.single.tlspin); never unchecked
        self._opener = urllib.request.build_opener(_NoRedirect, tlspin.Handler(tls_pin, tls_how))

    def same_origin(self, url: str) -> str:
        p = urllib.parse.urlsplit(url)
        if (p.scheme, p.hostname, p.port) != self.origin or p.username or p.password:
            self.guard.refuse(f"{url} is not on the station's own address")
        return url

    def send(self, method: str, url: str, body: bytes | None = None, headers: dict | None = None,
             auth: str | None = None, cleanup: bool = False) -> tuple[int, dict, bytes]:
        """(status, headers, body). An HTTP error status is returned, not raised: callers decide."""
        self.same_origin(url)
        self.guard.admit(cleanup)
        h = {"User-Agent": "baler-niagara/1", **(headers or {})}
        a = auth if auth is not None else self.auth
        if a:
            h["Authorization"] = a
        if self.cookies:
            h["Cookie"] = "; ".join(f"{k}={v}" for k, v in self.cookies.items())
        left = self.guard.remaining()
        timeout = TIMEOUT if left is None else max(1.0, min(TIMEOUT, left + (5 if cleanup else 0)))
        req = urllib.request.Request(url, data=body, method=method, headers=h)
        t0 = time.monotonic()
        try:
            with self._opener.open(req, timeout=timeout) as resp:
                status, rh, raw = resp.status, dict(resp.headers.items()), resp.read(MAX_BYTES + 1)
        except urllib.error.HTTPError as exc:
            status, rh = exc.code, dict(exc.headers.items()) if exc.headers else {}
            raw = exc.read(MAX_BYTES + 1) if exc.fp else b""
        except (urllib.error.URLError, TimeoutError, ConnectionError, OSError) as exc:
            refused = tlspin.unwrap(exc)
            if refused is not None:  # nothing was sent: said as it is, with the fingerprint, never as a failed read
                self.log.append({"method": method, "url": url, "error": f"certificate refused: {refused}"})
                raise refused from None
            self.log.append({"method": method, "url": url, "error": f"{type(exc).__name__}: {getattr(exc, 'reason', exc)}",
                             "request_headers": {k: strip_auth(k, v) for k, v in h.items()}})
            raise ServerError(f"{method} {url}: {getattr(exc, 'reason', exc)}") from None
        for v in [v for k, v in rh.items() if k.lower() == "set-cookie"]:
            c = http.cookies.SimpleCookie()
            try:
                c.load(v)
            except http.cookies.CookieError:
                continue
            self.cookies.update({k: m.value for k, m in c.items()})
        self.log.append({"method": method, "url": url, "status": status, "ms": round((time.monotonic() - t0) * 1000),
                         "request_headers": {k: strip_auth(k, v) for k, v in h.items()},
                         "request_body": (body or b"")[:self.keep].decode("utf-8", "replace") or None,
                         "response_headers": {k: strip_auth(k, v) for k, v in rh.items()},
                         "response_body": raw, "bytes": len(raw)})
        if len(raw) > MAX_BYTES:
            raise ServerError(f"{url} answered more than {MAX_BYTES // 1024 // 1024} MB")
        if 300 <= status < 400:
            where = _hdr(rh, "Location")
            self.mark_unexpected(f"redirected ({status})")
            raise Redirected(f"{method} {url} was redirected ({status}) to {where or 'nowhere said'}: not followed. "
                             "Give that address instead (a station that sends http:// to https:// wants --url https://..., "
                             "and one that adds a slash wants the path as it says)")
        return status, rh, raw

    def mark_unexpected(self, why: str, entry: dict | None = None) -> None:
        e = entry if entry is not None else (self.log[-1] if self.log else None)
        if e is not None:
            e["unexpected"] = why

    def tidy_log(self) -> list[dict]:
        """The log with bodies as text: whole for unexpected exchanges, capped otherwise."""
        out = []
        for e in self.log:
            e = dict(e)
            b = e.get("response_body")
            if isinstance(b, bytes):
                text = b.decode("utf-8", "replace")
                e["response_body"] = text if e.get("unexpected") else (text[:self.keep] + (" ..." if len(text) > self.keep else ""))
            out.append(e)
        return out


# ------------------------------------------------------------------ Haystack values

@dataclass(frozen=True)
class Ref:
    id: str
    dis: str | None = None


@dataclass(frozen=True)
class Num:
    val: float
    unit: str | None = None


@dataclass(frozen=True)
class DT:
    epoch: float
    tz: str | None
    text: str


class _Marker:
    """A Haystack Marker: distinct from a Bool true, which JSON gives as plain `true`."""

    def __repr__(self):
        return "MARKER"


MARKER = _Marker()


class Unknown(str):
    """A value whose encoding this client doesn't know (kept as its text, and reported)."""


def decode(v, unknown: list | None = None):
    """One value of haystack-java's JSON (HJsonWriter.java:118-125: "m:", "n:", "r:", "t:", "s:", ...,
    a plain string when it has no colon, HStr.java:53-56) or Hayson ({"_kind": ...})."""
    if isinstance(v, list):
        return [decode(x, unknown) for x in v]
    if isinstance(v, dict):
        if "_kind" in v:
            try:
                return _hayson(v, unknown)
            except (KeyError, ValueError, TypeError, AttributeError):  # a Hayson value missing its parts
                if unknown is not None:
                    unknown.append(json.dumps(v, default=str)[:80])
                return Unknown(json.dumps(v, default=str))
        return {k: decode(x, unknown) for k, x in v.items()}
    if not isinstance(v, str) or len(v) < 2 or v[1] != ":":
        return v
    p, rest = v[0], v[2:]
    try:
        if p == "m":
            return MARKER
        if p == "-":
            return None  # NA
        if p == "z":
            return None  # Remove
        if p == "s":
            return rest
        if p == "n":
            num, _, unit = rest.partition(" ")
            return Num(float({"INF": "inf", "-INF": "-inf", "NaN": "nan"}.get(num, num)), unit or None)
        if p == "r":
            rid, _, dis = rest.partition(" ")
            return Ref(rid, dis or None)
        if p == "t":
            iso, _, tz = rest.partition(" ")
            return DT(datetime.fromisoformat(iso.replace("Z", "+00:00")).timestamp(), tz or None, rest)
        if p in ("d", "h", "u", "c", "x", "b"):
            return rest
    except ValueError:
        pass
    if unknown is not None:
        unknown.append(v[:80])
    return Unknown(v)


def _hayson(v: dict, unknown):
    k = v["_kind"]
    if k == "marker":
        return MARKER
    if k == "number":
        val = v.get("val")
        return Num(float({"INF": "inf", "-INF": "-inf", "NaN": "nan"}.get(val, val)), v.get("unit"))
    if k == "ref":
        return Ref(v["val"], v.get("dis"))
    if k == "dateTime":
        return DT(datetime.fromisoformat(v["val"].replace("Z", "+00:00")).timestamp(), v.get("tz"), v["val"])
    if k in ("na", "remove"):
        return None
    if k in ("date", "time", "uri", "symbol", "coord", "xstr"):
        return v.get("val", json.dumps(v))
    if unknown is not None:
        unknown.append(json.dumps(v)[:80])
    return Unknown(json.dumps(v))


def plain(v):
    """A decoded value as JSON-friendly data (for reports)."""
    if v is MARKER:
        return True
    if isinstance(v, Ref):
        return "@" + v.id
    if isinstance(v, Num):
        return v.val if v.unit is None else f"{v.val} {v.unit}"
    if isinstance(v, DT):
        return v.text
    if isinstance(v, list):
        return [plain(x) for x in v]
    if isinstance(v, dict):
        return {k: plain(x) for k, x in v.items()}
    return v


def zinc_str(s: str) -> str:
    return '"' + s.replace("\\", "\\\\").replace('"', '\\"').replace("\n", "\\n") + '"'


def _b64url(b: bytes) -> str:
    return base64.urlsafe_b64encode(b).rstrip(b"=").decode()


def _b64url_dec(s: str) -> bytes:
    return base64.urlsafe_b64decode(s + "=" * (-len(s) % 4))


def _auth_params(header: str) -> tuple[str, dict]:
    scheme, _, rest = header.strip().partition(" ")
    out = {}
    for part in rest.split(","):
        k, _, v = part.strip().partition("=")
        if k:
            out[k.strip().lower()] = v.strip()
    return scheme.lower(), out


# ------------------------------------------------------------------ nhaystack

class NHaystack:
    """A Haystack client for nhaystack (and other Haystack servers), reads only unless the guard says.

    `url` is the servlet's root, e.g. https://station/haystack (nhaystack names its servlet
    "haystack", BNHaystackServlet.java:50)."""

    def __init__(self, url: str, user: str, password: str, http: Http | None = None, tls_pin: str | None = None):
        self.base = url.rstrip("/")
        self.user, self._password = user, password
        self.http = http or Http(self.base, tls_pin=tls_pin)
        self.method: str | None = None  # how sign-in went
        self.unknown: list[str] = []  # value encodings this client didn't understand
        self.watches: set[str] = set()
        self.secrets: list[str] = []  # what sign-in sent or got that must never be printed (tokens, proofs)

    # --- sign-in
    def login(self) -> str:
        """HELLO first (Haystack auth, project-haystack.org/doc/docHaystack/Auth). A 401 with a
        SCRAM challenge goes on to SCRAM-SHA-256; an answer that says Niagara without the Haystack
        handshake (401 Basic, a `Server: Niagara` header, or N4's 500 "wrong 4-byte ending" when it
        tries to decode HELLO as Basic: haystack-java BasicScheme.java:79-86) goes to HTTP Basic, as
        haystack-java's own client does (AuthClientContext.java:66-93)."""
        url = self.base + "/about"
        hello = f"HELLO username={_b64url(self.user.encode())}"
        status, h, body = self.http.send("GET", url, headers={"Accept": "application/json"}, auth=hello)
        www = _hdr(h, "WWW-Authenticate")
        server = _hdr(h, "Server").lower()
        if status == 200:
            self.method = "none (the station answered without sign-in)"
            return self.method
        scheme, params = _auth_params(www) if www else ("", {})
        if status == 401 and scheme == "scram":
            self._scram(url, params)
            self.method = f"Haystack auth: SCRAM-{params.get('hash', 'SHA-256').upper()} (HELLO handshake, then a bearer token)"
            return self.method
        basic = (status == 401 and scheme == "basic") or server.startswith("niagara") or (
            status == 500 and b"wrong 4-byte ending" in body)
        if basic:
            if status not in (401,):
                self.http.mark_unexpected("the station answered the Haystack HELLO this way; falling back to HTTP Basic "
                                          "(haystack-java BasicScheme.java:79-86 does the same)")
            tok = "Basic " + base64.b64encode(f"{self.user}:{self._password}".encode()).decode()
            st, _, _ = self.http.send("GET", url, headers={"Accept": "application/json"}, auth=tok)
            if st != 200:
                raise AuthFailed(f"HTTP Basic sign-in refused ({st})")
            self.http.auth = tok
            self.method = "HTTP Basic (the station did not offer the Haystack SCRAM handshake)"
            return self.method
        self.http.mark_unexpected("no sign-in method this client knows")
        raise AuthFailed(f"no sign-in method offered (HTTP {status}, WWW-Authenticate {scheme or 'absent'})")

    def _scram(self, url: str, params: dict) -> None:
        algo = params.get("hash", "SHA-256").replace("-", "").lower()
        if algo not in ("sha256", "sha1"):
            raise AuthFailed(f"SCRAM hash {params.get('hash')} not supported")
        hfn = getattr(hashlib, algo)
        token = params.get("handshaketoken", "")
        c_nonce = _b64url(secrets.token_bytes(18))
        name = self.user.replace("=", "=3D").replace(",", "=2C")  # a SCRAM saslname (RFC 5802 §5.1)
        c1_bare = f"n={name},r={c_nonce}"
        st, h, _ = self.http.send("GET", url, auth=f"SCRAM handshakeToken={token}, data={_b64url(('n,,' + c1_bare).encode())}")
        _, p1 = _auth_params(_hdr(h, "WWW-Authenticate"))
        if st != 401 or "data" not in p1:
            raise AuthFailed(f"SCRAM first message refused ({st})")
        token = p1.get("handshaketoken", token)
        try:
            s1 = _b64url_dec(p1["data"]).decode()
            sp = dict(x.split("=", 1) for x in s1.split(","))
            salt, iterations, s_nonce = base64.b64decode(sp["s"]), int(sp["i"]), sp["r"]
        except (KeyError, ValueError, TypeError) as exc:  # binascii.Error and UnicodeDecodeError are ValueErrors
            self.http.mark_unexpected("SCRAM server-first message not understood")
            raise AuthFailed(f"the station's SCRAM answer wasn't understood ({type(exc).__name__})") from None
        if not s_nonce.startswith(c_nonce):
            raise AuthFailed("server nonce does not extend the client's")
        salted = hashlib.pbkdf2_hmac(algo, self._password.encode(), salt, iterations)
        ckey = hmac.new(salted, b"Client Key", hfn).digest()
        c2_no_proof = f"c=biws,r={s_nonce}"
        auth_msg = f"{c1_bare},{s1},{c2_no_proof}"
        sig = hmac.new(hfn(ckey).digest(), auth_msg.encode(), hfn).digest()
        proof = base64.b64encode(bytes(a ^ b for a, b in zip(ckey, sig))).decode()
        final = _b64url(f"{c2_no_proof},p={proof}".encode())
        self.secrets += [token, proof, final]
        st, h, _ = self.http.send("GET", url, auth=f"SCRAM handshakeToken={token}, data={final}")
        if st != 200:
            raise AuthFailed(f"SCRAM sign-in refused ({st}): check the user and password")
        _, info = _auth_params("x " + _hdr(h, "Authentication-Info"))
        if "authtoken" not in info:
            raise AuthFailed("signed in but the station sent no authToken")
        if "data" in info:  # the server's proof it knew the password too (RFC 5802 §3)
            skey = hmac.new(salted, b"Server Key", hfn).digest()
            want = base64.b64encode(hmac.new(skey, auth_msg.encode(), hfn).digest()).decode()
            try:
                got = dict(x.split("=", 1) for x in _b64url_dec(info["data"]).decode().split(",")).get("v")
            except ValueError:
                got = None
            if got != want:
                raise AuthFailed("the station's SCRAM signature is wrong")
        self.secrets.append(info["authtoken"])
        self.http.auth = f"BEARER authToken={info['authtoken']}"

    # --- ops
    def _allowed(self, op: str) -> None:
        g = self.http.guard
        if op in HAYSTACK_READS or (op in HAYSTACK_WATCH and g.watches):
            return
        if g.read_only or op not in HAYSTACK_WATCH:
            g.refuse(f"Haystack op {op!r} is not a read: refused before sending (any method; haystack-java "
                     "takes GET parameters as the request, HOp.java:37-40)")

    def call(self, op: str, params: dict | None = None, zinc: str | None = None, cleanup: bool = False) -> dict:
        self._allowed(op)
        if self.method is None:
            self.login()
        url = f"{self.base}/{op}"
        if params:
            url += "?" + urllib.parse.urlencode(params)
        hdr = {"Accept": "application/json"}
        if zinc is not None:
            hdr["Content-Type"] = "text/zinc; charset=utf-8"
        st, h, body = self.http.send("POST" if zinc is not None else "GET", url,
                                     zinc.encode() if zinc is not None else None, hdr, cleanup=cleanup)
        if st != 200:
            self.http.mark_unexpected(f"HTTP {st} for {op}")
            raise ServerError(f"{op}: HTTP {st}")
        try:
            grid = json.loads(body)
        except ValueError:
            self.http.mark_unexpected(f"{op}: not JSON")
            raise ServerError(f"{op}: the answer isn't JSON ({_hdr(h, 'Content-Type')})") from None
        if not isinstance(grid, dict) or not isinstance(grid.get("meta") or {}, dict) or not isinstance(grid.get("rows") or [], list):
            self.http.mark_unexpected(f"{op}: JSON, but not a Haystack grid")
            raise ServerError(f"{op}: the answer is JSON but not a Haystack grid")
        meta = grid.get("meta") or {}
        if "err" in meta:
            self.http.mark_unexpected(f"{op}: error grid")
            raise ServerError(f"{op}: {plain(decode(meta.get('dis')))}")
        grid["rows"] = [d for d in (decode(r, self.unknown) for r in grid.get("rows") or []) if isinstance(d, dict)]
        grid["meta"] = decode(meta, self.unknown)
        return grid

    def about(self) -> dict:
        rows = self.call("about")["rows"]
        return rows[0] if rows else {}

    def ops(self) -> list[str]:
        return [r.get("name") for r in self.call("ops")["rows"]]

    def read(self, filter: str, limit: int | None = None) -> list[dict]:
        """nhaystack takes `limit` but has no paging (haystack-java HStdOps.java:148): one answer."""
        p = {"filter": filter}
        if limit:
            p["limit"] = str(limit)
        return self.call("read", p)["rows"]

    def read_id(self, rid: str) -> dict | None:
        rows = self.call("read", {"id": "@" + rid.lstrip("@")})["rows"]
        return rows[0] if rows and rows[0].get("id") else None

    def nav(self, nav_id: str | None = None) -> list[dict]:
        """navIds are plain strings - slot:/..., his:/..., sep:/... - not Refs (nhaystack Nav.java:90-99)."""
        return self.call("nav", {"navId": nav_id} if nav_id else None)["rows"]

    def his_read(self, rid: str, range_: str) -> list[tuple[float, object]]:
        """(epoch s, value). `range_` should be dates ("2026-01-01,2026-01-02"), which the server reads in
        the point's own tz: a dateTime range must be in that tz or haystack-java refuses it
        (HServer.java:327-328). Start is exclusive (nhaystack NHServer.java:332, 388)."""
        g = self.call("hisRead", {"id": "@" + rid.lstrip("@"), "range": range_})
        out = []
        for r in g["rows"]:
            ts = r.get("ts")
            if isinstance(ts, DT):
                v = r.get("val")
                out.append((ts.epoch, v.val if isinstance(v, Num) else v))
        return out

    def watch_open(self, ids: list[str], lease_s: int, dis: str = "Baler") -> tuple[str, list[dict], object]:
        """watchSub with a lease, always: nhaystack reads `lease.millis()` without a null check
        (NHServer.java:238), so a watchSub without one is an error grid."""
        z = f'ver:"3.0" watchDis:{zinc_str(dis)} lease:{int(lease_s * 1000)}ms\nid\n' + "".join(f"@{i.lstrip('@')}\n" for i in ids)
        g = self.call("watchSub", zinc=z)
        wid = g["meta"].get("watchId")
        if wid:
            self.watches.add(str(wid))
        return str(wid), g["rows"], g["meta"].get("lease")

    def watch_poll(self, wid: str, refresh: bool = True) -> list[dict]:
        z = f'ver:"3.0" watchId:{zinc_str(wid)}' + (" refresh" if refresh else "") + "\nid\n"
        return self.call("watchPoll", zinc=z)["rows"]

    def watch_close(self, wid: str) -> None:
        z = f'ver:"3.0" watchId:{zinc_str(wid)} close\nid\n'
        self.call("watchUnsub", zinc=z, cleanup=True)
        self.watches.discard(wid)

    def close_all(self) -> list[str]:
        failed = []
        for w in list(self.watches):
            try:
                self.watch_close(w)
            except (ServerError, Refused, Limit) as exc:
                failed.append(f"{w}: {exc}")
        return failed


def _hdr(h: dict, name: str) -> str:
    return next((v for k, v in h.items() if k.lower() == name.lower()), "")


# ------------------------------------------------------------------ discovery (nhaystack)

def slot_parts(slot_path: str | None) -> dict:
    """Where a component sits, from its slot path. Niagara's driver framework keeps networks under
    /Drivers and devices under a network (nhaystack readme.md §2.2's example paths:
    slot:/Drivers/NiagaraNetwork/jace1/points/NumericWritable); anything else gives just the parent."""
    if not slot_path:
        return {}
    path = slot_path.split("slot:", 1)[-1].strip("/")
    parts = [urllib.parse.unquote(p.replace("$", "%")) for p in path.split("/") if p]
    out = {"niagaraParent": "/" + "/".join(parts[:-1])} if len(parts) > 1 else {}
    if len(parts) >= 3 and parts[0] == "Drivers":
        out["niagaraNetwork"] = parts[1]
        if len(parts) >= 4:
            out["niagaraDevice"] = parts[2]
    return out


def discover(c: NHaystack, max_nav: int = 200, notes: list | None = None) -> dict[str, dict]:
    """Every point record the station shows: `read point`, then the nav trees breadth first within
    `max_nav` nav requests: sep:/ (the site-equip-point view) and his:/ (histories) always (Nav.java:
    312-331), because a station with no site or equip tags still lists its history-only logs there;
    and the component tree slot:/ only when `read point` failed, because then it is the one place a
    driver point with no history shows (Nav.java:334-404). When `read point` works it already holds
    every ControlPoint (readme §2.1), so the component tree would cost a JACE requests for nothing.
    A nav row for a point carries its whole record (Nav.java:380-381, createComponentTags); a point has
    child components (its extensions), so its row has a navId too (373-377), which isn't followed. In
    the component tree every row's id is a slot-path ref (388), so a point already known by its slot
    path (an S. id from read or sep:/) isn't listed again under its C. id."""
    notes = notes if notes is not None else []
    recs: dict[str, dict] = {}
    read_ok = True
    try:
        for r in c.read("point"):
            if isinstance(r.get("id"), Ref):
                recs[r["id"].id] = r
    except ServerError as exc:
        read_ok = False
        notes.append(f"read point failed ({exc}); listing by nav only, the component tree (slot:/) included")
    roots = ["sep:/", "his:/"] + ([] if read_ok else ["slot:/"])
    slots = {r.get("n4SlotPath") or r.get("axSlotPath") for r in recs.values()} - {None}
    queue: list[tuple[str | None, int]] = [(None, 0)]
    seen: set[str] = set()
    used = 0
    while queue and used < max_nav:
        nav_id, depth = queue.pop(0)
        used += 1
        try:
            rows = c.nav(nav_id)
        except ServerError as exc:
            notes.append(f"nav {nav_id or 'root'}: {exc}")
            continue
        if nav_id is None:  # the roots, in the order above
            rows = sorted((r for r in rows if r.get("navId") in roots), key=lambda r: roots.index(r["navId"]))
        for r in rows:
            rid, nid = r.get("id"), r.get("navId")
            if "point" in r:
                slot = r.get("n4SlotPath") or r.get("axSlotPath")
                if isinstance(rid, Ref) and rid.id not in recs and not (slot and slot in slots):
                    recs[rid.id] = r
                    if slot:
                        slots.add(slot)
                continue
            if isinstance(nid, str) and nid not in seen and depth < 12:
                seen.add(nid)
                queue.append((nid, depth + 1))
    if queue:
        notes.append(f"nav walk stopped after {max_nav} requests ({len(queue)} branches not read)")
    # With NHaystackService.showLinkedHistories on, a point's history is listed twice: the point with its
    # axHistoryRef, and the history's own H. record (nhaystack TagManager.java:894-895, SpaceManager.java:
    # 322-323). The H. record is left out: the history is read through its point.
    linked = {r["axHistoryRef"].id for r in recs.values() if isinstance(r.get("axHistoryRef"), Ref)}
    dup = sorted(k for k in recs if k in linked)
    for k in dup:
        del recs[k]
    if dup:
        notes.append(f"{len(dup)} history records left out: each is the history of a point listed (its axHistoryRef), "
                     "read through that point")
    return recs


def date_range(start: float, end: float, tz_hint: float = 1) -> str:
    """Dates covering [start, end] in any tz: a day either side, the extra filtered out by time."""
    a = datetime.fromtimestamp(start, timezone.utc).date() - timedelta(days=tz_hint)
    b = datetime.fromtimestamp(end, timezone.utc).date() + timedelta(days=tz_hint)
    return f"{a.isoformat()},{b.isoformat()}"


# ------------------------------------------------------------------ oBIX

OBIX_VALUES = ("real", "int", "bool", "str", "enum", "abstime", "reltime", "uri", "date", "time")
# oBIX 1.1 §4.2.7 facets, plus the names Niagara is commonly seen to add (not verified against Tridium's
# documentation, which wasn't publicly readable: see todo/niagara-notes.md).
FACETS = ("displayName", "display", "unit", "range", "precision", "min", "max", "status", "writable", "is", "tz",
          "trueText", "falseText")


def _local(tag: str) -> str:
    return tag.rsplit("}", 1)[-1]


def obix_value(el):
    if el.get("null") == "true" or el.get("val") is None:
        return None
    k, v = _local(el.tag), el.get("val")
    try:
        if k == "real":
            return float(v)
        if k == "int":
            return int(v)
    except ValueError:
        return v
    if k == "bool":
        return v == "true"
    return v


def obix_ts(text: str) -> float:
    dt = datetime.fromisoformat(text.strip().replace("Z", "+00:00"))
    return (dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)).timestamp()


def obix_abstime(epoch: float) -> str:
    return datetime.fromtimestamp(epoch, timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z")


class Obix:
    """oBIX over HTTP Basic (oBIX REST 1.0 §2.4 names RFC 2617). `base` is the lobby, e.g.
    https://station/obix/."""

    def __init__(self, base: str, user: str, password: str, http: Http | None = None, tls_pin: str | None = None):
        self.base = base if base.endswith("/") else base + "/"
        self.http = http or Http(self.base, tls_pin=tls_pin)
        if user:
            self.http.auth = "Basic " + base64.b64encode(f"{user}:{password}".encode()).decode()
        self.ops: dict[str, str] = {}  # op href -> its name, learned from the server's own answers
        self.op_of: dict[str, str] = {}  # op href -> the contract (`is`) of the object it belongs to
        self.watch_hrefs: set[str] = set()
        self.unknown: list[str] = []

    def url(self, href: str, rel: str | None = None) -> str:
        return urllib.parse.urljoin(rel or self.base, href)

    def _learn_ops(self, url: str, root) -> None:
        """The ops of the object answered (its direct children only), with the object's contract."""
        for op in root:
            if _local(op.tag) == "op" and op.get("name"):
                u = self.url(op.get("href") or (op.get("name") + "/"), url)
                self.ops[u], self.op_of[u] = op.get("name"), root.get("is") or ""

    def _parse(self, url: str, st: int, body: bytes):
        if st != 200:
            self.http.mark_unexpected(f"HTTP {st}")
            raise ServerError(f"{url}: HTTP {st}")
        try:
            root = ET.fromstring(body)
        except ET.ParseError as exc:
            self.http.mark_unexpected("not XML")
            raise ServerError(f"{url}: not oBIX XML ({exc})") from None
        if _local(root.tag) == "err":  # oBIX REST §2.2: an err comes with 200 OK
            self.http.mark_unexpected("oBIX err")
            raise ServerError(f"{url}: {root.get('display') or root.get('is') or 'err'}")
        self._learn_ops(url, root)
        return root

    def get(self, href: str, rel: str | None = None):
        url = self.url(href, rel)
        st, _, body = self.http.send("GET", url, headers={"Accept": "text/xml"})
        return self._parse(url, st, body)

    def invoke(self, url: str, body: str = "<obj/>", cleanup: bool = False):
        """POST to an op, only if it is a read: a history's query (an op of an obix:History under histories/,
        oBIX 1.1 §14.2), a watch service's make, or an op of a watch this client made. The op's name alone
        isn't trusted: a station may name any op `query`."""
        name = self.ops.get(url)
        g = self.http.guard
        contracts = self.op_of.get(url, "").split()
        ok = (name == "query" and "obix:History" in contracts and url.startswith(self.base + "histories/")) or (
            name in OBIX_WATCH_OPS and g.watches and (
                (name == "make" and "obix:WatchService" in contracts) or (name != "make" and self._is_ours(url))))
        if not ok:
            g.refuse(f"POST to {url} ({name or 'not an op this client learned'}) is not a read: refused before sending")
        st, _, raw = self.http.send("POST", url, body.encode(), {"Content-Type": "text/xml", "Accept": "text/xml"},
                                    cleanup=cleanup)
        return self._parse(url, st, raw)

    def _is_ours(self, url: str) -> bool:
        return any(url.startswith(w) for w in self.watch_hrefs)

    def put_lease(self, lease_href: str, seconds: int):
        """The one write a connector makes: the lease of a watch it opened (oBIX 1.1 §12.4.5). Never in
        the owner's check (its guard is read-only)."""
        g = self.http.guard
        if g.read_only or not g.lease_writes or not self._is_ours(lease_href):
            g.refuse(f"PUT {lease_href} is a write: refused before sending")
        st, _, raw = self.http.send("PUT", lease_href, f'<reltime val="PT{int(seconds)}S"/>'.encode(),
                                    {"Content-Type": "text/xml"})
        return self._parse(lease_href, st, raw)

    # --- reading
    def lobby(self) -> dict:
        root = self.get("")
        return {(el.get("name") or el.get("href")): self.url(el.get("href"), self.base)
                for el in root if el.get("href") is not None}

    def about(self, href: str | None = None) -> dict:
        root = self.get(href or "about/")
        return {el.get("name"): el.get("val") for el in root if el.get("name")}

    def children(self, url: str) -> list:
        root = self.get(url)
        return [(self.url(el.get("href"), url), el) for el in root if el.get("href") is not None]

    def walk(self, href: str, max_requests: int = 200, max_points: int = 5000, notes: list | None = None) -> list[dict]:
        """Value objects under `href`, breadth first: each a dict of identification fields. Stops after
        `max_requests` GETs or `max_points` points (noted)."""
        notes = notes if notes is not None else []
        start = self.url(href)
        queue, seen, out, used = [start], {start}, [], 0
        while queue and used < max_requests and len(out) < max_points:
            url = queue.pop(0)
            used += 1
            try:
                kids = self.children(url)
            except ServerError as exc:
                notes.append(str(exc))
                continue
            for kurl, el in kids:
                kind = _local(el.tag)
                if not kurl.startswith(start):
                    continue
                if kind in OBIX_VALUES:
                    out.append(self.point_meta(kurl, el))
                elif kind in ("obj", "ref", "list") and kurl not in seen:
                    seen.add(kurl)
                    if (el.get("is") or "").find("obix:History") >= 0:
                        out.append({**self.point_meta(kurl, el), "history": True})
                    else:
                        queue.append(kurl)
        if queue:
            notes.append(f"walk of {href} stopped after {used} requests ({len(queue)} branches not read)")
        return out

    def point_meta(self, url: str, el) -> dict:
        """Every identification field oBIX gives on the element: name, href, its facets (oBIX 1.1 §4.2.7),
        and the path of its parents."""
        rel = url.removeprefix(self.base)
        meta = {"href": rel, "name": el.get("name"), "kind": _local(el.tag)}
        for f in FACETS:
            if el.get(f) is not None:
                meta[f] = el.get(f)
        desc = next((c.get("val") for c in el if c.get("name") in ("description", "desc")), None)
        if desc:
            meta["description"] = desc
        if _local(el.tag) in OBIX_VALUES:
            meta["value"] = obix_value(el)
        parts = [urllib.parse.unquote(p.replace("$", "%")) for p in rel.strip("/").split("/") if p]
        if parts and parts[0] == "config":
            parts = parts[1:]
        meta["path"] = "/" + "/".join(parts)
        meta.update(slot_parts("/" + "/".join(parts)))
        return meta

    def range_names(self, href: str, rel: str) -> list[str]:
        """The names of an enum/bool range (oBIX 1.1 §4.2.7.7: `range` refers to an obix:Range list)."""
        root = self.get(href, rel)
        return [el.get("displayName") or el.get("name") for el in root.iter() if _local(el.tag) == "obj" and el.get("name")]

    def query_href(self, url: str, root=None) -> str | None:
        root = root if root is not None else self.get(url)
        for op in root.iter():
            if _local(op.tag) == "op" and op.get("name") == "query":
                return self.url(op.get("href") or "query/", url)
        return None

    def history(self, query_url: str, start: float | None = None, end: float | None = None,
                limit: int = 1000) -> list[tuple[float, object]]:
        """One HistoryFilter query (oBIX 1.1 §14.2.1: start and end both inclusive)."""
        flt = ('<obj is="obix:HistoryFilter">' + f'<int name="limit" val="{limit}"/>'
               + (f'<abstime name="start" val="{obix_abstime(start)}"/>' if start is not None else "")
               + (f'<abstime name="end" val="{obix_abstime(end)}"/>' if end is not None else "") + "</obj>")
        res = self.invoke(query_url, flt)
        data = next((e for e in res if e.get("name") == "data"), None)
        out = []
        for rec in (list(data) if data is not None else []):
            ts = next((e.get("val") for e in rec if e.get("name") == "timestamp"), None)
            val = next((e for e in rec if e.get("name") == "value"), None)
            if ts is not None and val is not None:
                try:
                    out.append((obix_ts(ts), obix_value(val)))
                except ValueError:
                    self.unknown.append(f"timestamp {ts[:60]!r}")
                    self.http.mark_unexpected("a history timestamp this client can't read")
        return out

    # --- watches (oBIX 1.1 §12)
    def watch_make(self, service_url: str) -> tuple[str, str | None, str | None]:
        """(watch url, its lease href, the lease the station set)."""
        svc = self.get(service_url)
        make = next((u for u, n in self.ops.items() if n == "make" and u.startswith(service_url)), None)
        if make is None:
            make = self.url(next((op.get("href") for op in svc.iter() if _local(op.tag) == "op" and op.get("name") == "make"),
                                 "make/"), service_url)
            self.ops[make], self.op_of[make] = "make", svc.get("is") or ""
        self.op_of[make] = self.op_of.get(make, "") + " obix:WatchService"  # the lobby's watch service (oBIX 1.1 §5)
        w = self.invoke(make, "<obj/>")
        wurl = self.url(w.get("href") or "", make)
        self.watch_hrefs.add(wurl)
        self._learn_ops(wurl, w)
        lease = next((e for e in w if e.get("name") == "lease"), None)
        return wurl, (self.url(lease.get("href") or "lease/", wurl) if lease is not None else None), (
            lease.get("val") if lease is not None else None)

    def _watch_op(self, wurl: str, name: str) -> str:
        u = next((u for u, n in self.ops.items() if n == name and u.startswith(wurl)), None)
        if u is None:
            u = self.url(name + "/", wurl)
            self.ops[u] = name
        return u

    def _watch_out(self, res) -> list[dict]:
        vals = next((e for e in res if e.get("name") == "values"), None)
        return [{"href": e.get("href"), "kind": _local(e.tag), "value": obix_value(e),
                 **{f: e.get(f) for f in FACETS if e.get(f) is not None}} for e in (list(vals) if vals is not None else [])]

    def watch_add(self, wurl: str, hrefs: list[str]) -> list[dict]:
        body = '<obj is="obix:WatchIn"><list name="hrefs">' + "".join(f'<uri val="{h}"/>' for h in hrefs) + "</list></obj>"
        return self._watch_out(self.invoke(self._watch_op(wurl, "add"), body))

    def watch_poll(self, wurl: str, refresh: bool = False) -> list[dict]:
        return self._watch_out(self.invoke(self._watch_op(wurl, "pollRefresh" if refresh else "pollChanges")))

    def watch_delete(self, wurl: str) -> None:
        self.invoke(self._watch_op(wurl, "delete"), cleanup=True)
        self.watch_hrefs.discard(wurl)

    def close_all(self) -> list[str]:
        failed = []
        for w in list(self.watch_hrefs):
            try:
                self.watch_delete(w)
            except (ServerError, Refused, Limit) as exc:
                failed.append(f"{w}: {exc}")
        return failed
