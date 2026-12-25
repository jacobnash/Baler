"""Stand-in Niagara stations for tests: an nhaystack-like Haystack server and a Niagara-oBIX-like server,
in-process on 127.0.0.1, port 0.

These are NOT Niagara. No real station has been tested; each behaviour below is built from a public
source and says which:

- nhaystack (N4): github.com/ci-richard-mcelhinney/nhaystack @ 01d3d0c (AFL-3.0), "nhaystack X.java:N"
  under nhaystack-rt/src/nhaystack/; the readme as "nhaystack readme §N".
- nhaystack (AX): the same repository's `ax` branch @ 3d1b987 (AFL-3.0), "nhaystack-ax X.java:N" under
  src/nhaystack/.
- haystack-java (the library nhaystack serves through): github.com/skyfoundry/haystack-java (AFL-3.0),
  "haystack-java X.java:N" under src/main/java/org/projecthaystack/.
- Haystack auth: project-haystack.org/doc/docHaystack/Auth.
- oBIX: OASIS oBIX 1.1 (cs01) "oBIX 1.1 §N", and oBIX REST Bindings 1.0 "oBIX REST §N".
- The Niagara oBIX URL layout (/obix/config/..., /obix/histories/<station>/<name>/) is NOT from a
  Tridium document (Tridium's docs were not publicly readable): it is the layout Baler's oBIX connector
  already assumed (src/baler/single/conn_obix.py's example href) and is marked "unverified" below.

Both servers record every request that would change the station (`writes`), so a test can prove a
client never sent one.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import random
import re
import secrets
import threading
import time
import urllib.parse
import uuid
from datetime import date, datetime, timedelta
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from zoneinfo import ZoneInfo

PORTS = range(18900, 19000)  # the stand-ins listen on loopback in this range only


def bind(make):
    """make(port) for a free port in PORTS (a server that binds as it is made)."""
    for port in random.sample(PORTS, len(PORTS)):
        try:
            return make(port)
        except OSError:
            continue
    raise OSError(f"no free port in {PORTS.start}-{PORTS.stop - 1}")


def _listen(handler, tls=None) -> tuple[ThreadingHTTPServer, str]:
    """A server on loopback, HTTPS when `tls` (a server-side ssl.SSLContext; load another certificate into
    it and the next connections get that one) is given; and its scheme://host:port."""
    httpd = bind(lambda port: ThreadingHTTPServer(("127.0.0.1", port), handler))
    if tls is not None:
        httpd.socket = tls.wrap_socket(httpd.socket, server_side=True)
    return httpd, f"{'https' if tls else 'http'}://127.0.0.1:{httpd.server_address[1]}"


OLSON = {"New_York": "America/New_York", "Chicago": "America/Chicago", "UTC": "UTC", "London": "Europe/London"}


def from_niagara(path: str) -> str:
    """slot path -> id path: '/'->'.', '$20'->'-', '$'->'~' (nhaystack util/SlotUtil.java:23-56)."""
    return path.replace("/", ".").replace("$20", "-").replace("$", "~")


def to_niagara(path: str) -> str:
    """The reverse (nhaystack util/SlotUtil.java:68-85)."""
    return path.replace(".", "/").replace("-", "$20").replace("~", "$")


class Comp:
    """A component in the stand-in station's component space."""

    def __init__(self, slot, kind="Number", unit=None, tz="New_York", his=None, cur_val=None, writable=False,
                 enum=None, tags=None, cov=False, facets=None, ax_type="control:NumericWritable", dis=None, sep=None):
        self.slot = slot  # e.g. /Drivers/BacnetNetwork/AHU1/points/SAT
        self.kind, self.unit, self.tz, self.his = kind, unit, tz, his  # his: list of (epoch, value) or None
        self.cur_val, self.writable, self.enum, self.tags = cur_val, writable, enum, dict(tags or {})
        self.cov, self.facets, self.ax_type, self.dis, self.sep = cov, dict(facets or {}), ax_type, dis, sep
        # a history's id is set when its extension is made and stays when the point is renamed
        self.history_name = slot.rstrip("/").rsplit("/", 1)[-1]


# ------------------------------------------------------------------ Haystack JSON as haystack-java writes it

MARK = "\u2713marker"  # a Marker; a Python True is a Bool


def hj(v) -> object:
    """haystack-java's JSON value encoding (io/HJsonWriter.java:118-125; HMarker.java:32, HNum.java:116-122,
    HRef.java:63-69, HDateTime.java:202-208, HStr.java:53-56 adds "s:" only when the string has a colon)."""
    if v == MARK:
        return "m:"
    if isinstance(v, bool):
        return v
    if isinstance(v, tuple) and v[0] == "ref":
        return f"r:{v[1]}" + (f" {v[2]}" if len(v) > 2 and v[2] else "")
    if isinstance(v, tuple) and v[0] == "num":
        return f"n:{v[1]!r}" + (f" {v[2]}" if v[2] else "")
    if isinstance(v, tuple) and v[0] == "dt":
        return f"t:{v[1]} {v[2]}"
    if isinstance(v, (int, float)):
        return f"n:{float(v)!r}"
    if isinstance(v, str):
        return "s:" + v if ":" in v else v
    return v


def grid(rows: list[dict], meta: dict | None = None, ver="3.0") -> dict:
    """haystack-java HJsonWriter.java:60-70: meta (with ver), cols, rows."""
    cols = []
    for r in rows:
        for k in r:
            if k not in cols:
                cols.append(k)
    return {"meta": {"ver": ver, **{k: hj(v) for k, v in (meta or {}).items()}}, "cols": [{"name": c} for c in cols],
            "rows": [{k: hj(v) for k, v in r.items()} for r in rows]}


def err_grid(dis: str, ver="3.0") -> dict:
    """An op's exception as an error grid, HTTP 200 (haystack-java server/HOp.java:44-52)."""
    return {"meta": {"ver": ver, "err": "m:", "dis": dis, "errTrace": "java.lang.Exception: " + dis}, "cols": [{"name": "empty"}],
            "rows": []}


def ts_text(epoch: float, tz: str) -> str:
    dt = datetime.fromtimestamp(epoch, ZoneInfo(OLSON[tz]))
    return dt.isoformat(timespec="milliseconds")


class NHaystackStandIn:
    """An nhaystack-like station.

    mode: "n4-scram" - N4 serving the Haystack SCRAM handshake;
          "n4-basic" - N4 whose web service takes HTTP Basic only: it answers the Haystack HELLO with a 500
                       "wrong 4-byte ending" (haystack-java auth/BasicScheme.java:85-86, "detect N4 by their bug")
                       and a Server: Niagara header (BasicScheme.java:82-83);
          "ax-basic" - Niagara AX: 401 with a Basic challenge (BasicScheme.java:79-80), about's productName
                       "Niagara AX" (nhaystack-ax server/NHServer.java:86). Grids are ver 3.0 like N4's: the
                       haystack-java in the AX module writes 3.0 (HJsonWriter.java:64's default), no source
                       gives 2.0.
    """

    def __init__(self, mode="n4-scram", user="reader", password="station-pw", comps=None, histories=None,
                 station="demoStation", delay=0.0, read_broken=False, iterations=4096, show_linked_histories=False, tls=None):
        self.mode, self.user, self.password, self.station = mode, user, password, station
        # NHaystackService.showLinkedHistories, default false (nhaystack BNHaystackService.java:50; AX
        # BNHaystackService.java:128). Off: a point's history shows only as the point's `his`, with no
        # axHistoryRef and no H. record of its own. On: the point carries axHistoryRef (TagManager.java:894-895)
        # and the history keeps its H. record as well (SpaceManager.java:322-323), so it is listed twice.
        self.show_linked = show_linked_histories
        self.comps: list[Comp] = list(comps or [])
        self.histories = dict(histories or {})  # history-only: name -> (tz, [(epoch, val)])
        self.delay, self.read_broken = delay, read_broken
        self.salt, self.iterations = secrets.token_bytes(16), iterations
        self.handshakes: dict[str, dict] = {}
        self.tokens: set[str] = set()
        self.proofs: list[str] = []  # each SCRAM client proof received, so a test can look for it in a report
        self.sessions: set[str] = set()
        self.watches: dict[str, dict] = {}
        self.writes: list[str] = []  # any request that changed the station
        self.requests: list[tuple[str, str]] = []
        self.ver = "3.0"
        self.httpd, origin = _listen(self._handler(), tls)
        self.url = origin + "/haystack"
        threading.Thread(target=self.httpd.serve_forever, daemon=True).start()

    def stop(self):
        self.httpd.shutdown()
        self.httpd.server_close()

    def open_watches(self) -> list[str]:
        now = time.time()
        return [w for w, x in self.watches.items() if not x["closed"] and x["expires"] > now]

    # --- ids
    def comp_id(self, c: Comp) -> str:
        """"C." + the slot path made id-friendly (nhaystack server/TagManager.java:240-247), or "S.site.equip.point"
        when the point sits in a site-equip-point tree (nhaystack readme §6; TagManager.java:249-255)."""
        if c.sep:
            return "S." + from_niagara(c.sep)
        return "C." + from_niagara(c.slot.strip("/"))

    def his_id(self, name: str) -> str:
        """"H." + station.history (nhaystack readme §6; NHRef.java:114)."""
        return "H." + from_niagara(f"{self.station}/{name}")

    def rename(self, old_slot: str, new_slot: str) -> None:
        """A slot renamed in Workbench: its id changes with it (ids are the slot path, readme §6)."""
        for c in self.comps:
            if c.slot == old_slot:
                c.slot = new_slot

    # --- records (nhaystack server/TagManager.java:543-612 and 880-950)
    def rec(self, c: Comp) -> dict:
        name = c.slot.rstrip("/").rsplit("/", 1)[-1]
        nav = name.replace("$20", " ")
        r = {"id": ("ref", self.comp_id(c), c.dis or nav), "dis": c.dis or nav, "navName": nav,
             "axType": c.ax_type, "point": MARK, "cur": MARK}
        # axSlotPath for old clients and n4SlotPath for new (TagManager.java:571-578); AX has only axSlotPath
        # (nhaystack-ax TagManager.java:270)
        r["axSlotPath"] = "slot:" + c.slot
        if self.mode != "ax-basic":
            r["n4SlotPath"] = "slot:" + c.slot
        if c.his is not None:
            r["his"] = MARK  # a linked history makes the point `his` (TagManager.java:888-893)
            if self.show_linked:  # only when showLinkedHistories (TagManager.java:894-895)
                r["axHistoryRef"] = ("ref", self.his_id(c.history_name))
            if c.tz:
                r["tz"] = c.tz  # left out when the station's tz isn't an Olson one (readme §5.2; TagManager.java:898-902)
            if c.cov:
                r["hisInterpolate"] = "cov"  # a COV history extension (TagManager.java:904-910)
        if c.writable:
            r["writable"] = MARK  # TagManager.java:914-917
        r["kind"] = c.kind  # TagManager.java:1278-1316
        if c.unit and c.kind == "Number":
            r["unit"] = c.unit
        if c.enum:
            r["enum"] = c.enum  # Bool: the true/false text; enum: the range (TagManager.java:1299-1310)
        for f in ("minVal", "maxVal", "precision"):  # from the facets (TagManager.java:932-938)
            if f in c.facets:
                r[f] = c.facets[f]
        if c.cur_val is not None:
            r["curVal"] = ("num", float(c.cur_val), c.unit) if c.kind == "Number" else c.cur_val
            r["curStatus"] = "ok"  # TagManager.java:923-929; nhaystack readme §2.3
        r["axStatus"] = "ok"  # TagManager.java:930
        if c.tags:
            r["axAnnotated"] = MARK  # a "haystack" slot on the component (readme §3.1; TagManager.java:557-560)
            r.update({k: MARK if v is True else v for k, v in c.tags.items()})
        return r

    def history(self, name: str):
        """(tz, records) of a history: a history-only one, or a point's when its H. record is shown."""
        if name in self.histories:
            return self.histories[name]
        c = next(c for c in self.comps if c.his is not None and c.history_name == name)
        return c.tz, c.his

    def shown_histories(self) -> list[str]:
        """Histories with an H. record: those with no point, and with showLinkedHistories every point's too."""
        linked = [c.history_name for c in self.comps if c.his is not None] if self.show_linked else []
        return list(self.histories) + linked

    def his_rec(self, name: str) -> dict:
        """A history's own record (nhaystack readme §2.1; TagManager.java:655-725)."""
        tz, _ = self.history(name)
        r = {"id": ("ref", self.his_id(name), name), "dis": name, "navName": name, "axType": "history:HistoryConfig",
             "axHistoryId": f"/{self.station}/{name}", "point": MARK, "his": MARK, "kind": "Number"}
        if self.mode != "ax-basic":
            r["n4HistoryId"] = f"/{self.station}/{name}"  # TagManager.java:684-685
        if tz:
            r["tz"] = tz
        return r

    def all_recs(self) -> list[dict]:
        return [self.rec(c) for c in self.comps] + [self.his_rec(n) for n in self.shown_histories()]

    def find(self, rid: str):
        """Resolve an id: C. / S. / H. (TagManager.java:142-195); old base64 c./h. ids aren't modelled."""
        rid = rid.lstrip("@").split(" ")[0]
        for c in self.comps:
            if self.comp_id(c) == rid or "C." + from_niagara(c.slot.strip("/")) == rid:
                return c
        for n in self.shown_histories():
            if self.his_id(n) == rid:
                return n
        return None

    # --- filters: a few shapes are enough for a stand-in; anything else is the error grid a client must handle
    def matches(self, r: dict, flt: str) -> bool:
        terms = [t.strip() for t in flt.split(" and ")]
        if " or " in flt:
            return any(self.matches(r, p.strip()) for p in flt.split(" or "))
        return all(t in r for t in terms)

    # --- history (nhaystack server/NHServer.java:335-505, haystack-java HServer.java:293-330)
    def range(self, text: str, tz: str):
        z = ZoneInfo(OLSON[tz])
        text = text.strip()

        def midnight(d: date) -> float:
            return datetime(d.year, d.month, d.day, tzinfo=z).timestamp()
        today = datetime.now(z).date()
        if text == "today":
            return midnight(today), midnight(today + timedelta(days=1))
        if text == "yesterday":
            return midnight(today - timedelta(days=1)), midnight(today)
        a, _, b = text.partition(",")
        if "T" not in a:  # dates, inclusive, in the point's tz (HDateTimeRange.java:68-78)
            da = date.fromisoformat(a)
            db = date.fromisoformat(b) if b else da
            return midnight(da), midnight(db + timedelta(days=1))
        # dateTimes: "<iso> <tz>"; the range's tz must be the point's (HServer.java:327-328)
        sa, tza = a.split(" ") if " " in a else (a, None)
        sb, tzb = (b.split(" ") if " " in b else (b, None)) if b else (None, None)
        if tza != tz or (sb and tzb != tz):
            raise ValueError(f"range.tz != rec: {tza} != {tz}")
        start = datetime.fromisoformat(sa.replace("Z", "+00:00")).timestamp()
        end = datetime.fromisoformat(sb.replace("Z", "+00:00")).timestamp() if sb else time.time()
        return start, end

    def his_read(self, rid: str, rng: str) -> dict:
        target = self.find(rid)
        if target is None:
            return err_grid(f"UnknownRecException: {rid}", self.ver)
        if isinstance(target, Comp):
            tz, data, unit = target.tz, target.his, target.unit
            if data is None:
                return grid([], {"id": ("ref", rid)}, self.ver)  # no history: an empty grid (NHServer.java:349-353)
        else:
            (tz, data), unit = self.history(target), None
        if not tz:  # haystack-java HServer.java:302-306
            return err_grid("Rec missing or invalid 'tz' tag", self.ver)
        try:
            start, end = self.range(rng, tz)
        except ValueError as exc:
            return err_grid(str(exc), self.ver)
        # timeQuery is inclusive at both ends; the start itself is dropped (NHServer.java:366-389)
        rows = [{"ts": ("dt", ts_text(t, tz), tz), "val": ("num", float(v), unit) if isinstance(v, (int, float)) and not isinstance(v, bool) else v}
                for t, v in data if start < t <= end]
        return grid(rows, {"id": ("ref", rid), "hisStart": ("dt", ts_text(start, tz), tz), "hisEnd": ("dt", ts_text(end, tz), tz)}, self.ver)

    # --- the HTTP side
    def _handler(self):
        srv = self

        class H(BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def send(self, code, body, ctype="application/json", headers=None):
                data = body if isinstance(body, bytes) else json.dumps(body).encode()
                self.send_response(code)
                self.send_header("Content-Type", ctype)
                self.send_header("Content-Length", str(len(data)))
                self.send_header("Server", "Niagara Web Server/4.10.1.36" if srv.mode != "ax-basic" else "Niagara Web Server/3.8.41")
                for k, v in (headers or {}).items():
                    self.send_header(k, v)
                self.end_headers()
                self.wfile.write(data)

            def do_GET(self):
                self.route("GET")

            def do_POST(self):
                self.route("POST")

            def do_PUT(self):
                srv.writes.append(f"PUT {self.path}")
                self.send(405, b"")

            def do_DELETE(self):
                srv.writes.append(f"DELETE {self.path}")
                self.send(405, b"")

            # auth: Haystack HELLO/SCRAM/BEARER (project-haystack.org/doc/docHaystack/Auth) or Basic
            def authed(self) -> bool:
                a = self.headers.get("Authorization", "")
                if a.startswith("BEARER authToken=") and a.split("=", 1)[1] in srv.tokens:
                    return True
                if a.startswith("Basic ") and srv.mode != "n4-scram":
                    u, _, p = base64.b64decode(a[6:]).decode().partition(":")
                    if (u, p) == (srv.user, srv.password):
                        sid = secrets.token_hex(8)
                        srv.sessions.add(sid)
                        self._cookie = sid
                        return True
                ck = self.headers.get("Cookie", "")
                return any(f"niagara_session={s}" in ck for s in srv.sessions)

            def handshake(self) -> bool:
                """True when this request was an auth step (and has been answered)."""
                a = self.headers.get("Authorization", "")
                if a.startswith("HELLO "):
                    if srv.mode == "n4-basic":
                        # N4 decodes the HELLO as Basic and fails (haystack-java BasicScheme.java:85-86)
                        self.send(500, b"java.lang.IllegalArgumentException: wrong 4-byte ending unit", "text/plain")
                        return True
                    if srv.mode == "ax-basic":
                        self.send(401, b"", "text/plain", {"WWW-Authenticate": 'Basic realm="Niagara"'})
                        return True
                    tok = secrets.token_hex(8)
                    srv.handshakes[tok] = {}
                    self.send(401, b"", "text/plain", {"WWW-Authenticate": f"SCRAM hash=SHA-256, handshakeToken={tok}"})
                    return True
                if a.startswith("SCRAM ") and srv.mode == "n4-scram":
                    p = dict(x.strip().split("=", 1) for x in a[6:].split(","))
                    tok, data = p.get("handshakeToken"), p.get("data", "")
                    st = srv.handshakes.get(tok)
                    msg = base64.urlsafe_b64decode(data + "=" * (-len(data) % 4)).decode()
                    if st is None:
                        self.send(403, b"")
                        return True
                    if "c1" not in st:  # client-first: n,,n=user,r=nonce (RFC 5802 via Haystack Auth)
                        bare = msg[3:]
                        kv = dict(x.split("=", 1) for x in bare.split(","))
                        if kv.get("n", "").replace("=2C", ",").replace("=3D", "=") != srv.user:  # saslname, RFC 5802 §5.1
                            self.send(403, b"")
                            return True
                        st["c1"] = bare
                        st["r"] = kv["r"] + secrets.token_hex(8)
                        st["s1"] = f"r={st['r']},s={base64.b64encode(srv.salt).decode()},i={srv.iterations}"
                        d = base64.urlsafe_b64encode(st["s1"].encode()).rstrip(b"=").decode()
                        self.send(401, b"", "text/plain", {"WWW-Authenticate": f"SCRAM handshakeToken={tok}, hash=SHA-256, data={d}"})
                        return True
                    kv = dict(x.split("=", 1) for x in msg.split(","))
                    srv.proofs.append(kv.get("p", ""))
                    no_proof = msg.rsplit(",p=", 1)[0]
                    salted = hashlib.pbkdf2_hmac("sha256", srv.password.encode(), srv.salt, srv.iterations)
                    ckey = hmac.new(salted, b"Client Key", hashlib.sha256).digest()
                    auth_msg = f"{st['c1']},{st['s1']},{no_proof}"
                    sig = hmac.new(hashlib.sha256(ckey).digest(), auth_msg.encode(), hashlib.sha256).digest()
                    want = base64.b64encode(bytes(x ^ y for x, y in zip(ckey, sig))).decode()
                    del srv.handshakes[tok]
                    if kv.get("p") != want or kv.get("r") != st["r"]:
                        self.send(403, b"")  # Haystack Auth: a failed proof is 403
                        return True
                    skey = hmac.new(salted, b"Server Key", hashlib.sha256).digest()
                    v = base64.b64encode(hmac.new(skey, auth_msg.encode(), hashlib.sha256).digest()).decode()
                    token = secrets.token_hex(16)
                    srv.tokens.add(token)
                    d = base64.urlsafe_b64encode(f"v={v}".encode()).rstrip(b"=").decode()
                    self.send(200, grid([{"serverName": srv.station}], ver=srv.ver), headers={
                        "Authentication-Info": f"authToken={token}, hash=SHA-256, data={d}"})
                    return True
                return False

            def route(self, method):
                if srv.delay:
                    time.sleep(srv.delay)
                u = urllib.parse.urlsplit(self.path)
                op = u.path.rstrip("/").rsplit("/", 1)[-1]
                srv.requests.append((method, op))
                self._cookie = None
                if self.handshake():
                    return
                if not self.authed():
                    if srv.mode == "n4-scram":
                        self.send(401, b"", "text/plain", {"WWW-Authenticate": "SCRAM hash=SHA-256"})
                    else:
                        self.send(401, b"", "text/plain", {"WWW-Authenticate": 'Basic realm="Niagara"'})
                    return
                # GET parameters become the request grid, any op (haystack-java server/HOp.java:37-40, 87-108)
                if method == "GET":
                    req = {k: v[0] for k, v in urllib.parse.parse_qs(u.query).items()}
                    meta, rows = {}, [req] if req else []
                else:
                    meta, rows = self.zinc(self.rfile.read(int(self.headers.get("Content-Length") or 0)).decode())
                out = self.op(op, meta, rows)
                hdr = {"Set-Cookie": f"niagara_session={self._cookie}; Path=/; HttpOnly"} if self._cookie else None
                self.send(200, out, headers=hdr)

            @staticmethod
            def zinc(text: str):
                """Just enough Zinc for the bodies clients POST (watchSub/Poll/Unsub, pointWrite)."""
                lines = [ln for ln in text.replace("\r", "").split("\n") if ln.strip()]
                meta = {}
                for part in _zinc_meta(lines[0]) if lines else []:
                    k, _, v = part.partition(":")
                    meta[k] = v.strip('"') if v else True
                cols = [c.strip() for c in lines[1].split(",")] if len(lines) > 1 else []
                rows = [dict(zip(cols, [x.strip().strip('"') for x in ln.split(",")])) for ln in lines[2:]]
                return meta, rows

            def op(self, op, meta, rows):
                v = srv.ver
                if op == "about":  # nhaystack server/NHServer.java:84-95; nhaystack-ax NHServer.java:80-95
                    ax = srv.mode == "ax-basic"
                    return grid([{"serverName": srv.station, "productName": "Niagara AX" if ax else "Niagara 4",
                                  "productVersion": "3.8.41" if ax else "4.10.1.36", "productUri": "u:http://www.tridium.com/",
                                  "moduleName": "nhaystack", "moduleVersion": "1.2.5" if ax else "3.2.0",
                                  "haystackVersion": v}], ver=v)
                if op == "ops":  # nhaystack server/NHServer.java:918; nhaystack-ax NHServer.java:713-730
                    names = ["about", "ops", "formats", "read", "nav", "watchSub", "watchUnsub", "watchPoll", "pointWrite",
                             "hisRead", "hisWrite", "invokeAction", "extendedRead", "extended", "alarmAck"]
                    if srv.mode != "ax-basic":
                        names.append("alarmRead")
                    return grid([{"name": n, "summary": n} for n in names], ver=v)
                if op == "formats":
                    return grid([{"mime": "text/zinc", "receive": MARK, "send": MARK},
                                 {"mime": "application/json", "send": MARK}], ver=v)
                if op == "read":
                    if srv.read_broken:
                        return err_grid("NullPointerException", v)
                    row = rows[0] if rows else {}
                    if "id" in row:
                        t = srv.find(row["id"])
                        if t is None:
                            return grid([{"id": None}], ver=v)
                        return grid([srv.rec(t) if isinstance(t, Comp) else srv.his_rec(t)], ver=v)
                    flt = row.get("filter", "")
                    if not all(t.replace(" or ", " ").replace(" and ", " ").replace(" ", "").isalnum() for t in [flt]):
                        return err_grid(f"filter not understood by this stand-in: {flt}", v)
                    got = [r for r in srv.all_recs() if srv.matches(r, flt)]
                    lim = int(row.get("limit") or 0)  # honoured, no paging (haystack-java server/HStdOps.java:148-149)
                    return grid(got[:lim] if lim else got, ver=v)
                if op == "nav":
                    return self.nav(rows[0].get("navId") if rows else None)
                if op == "hisRead":
                    row = rows[0]
                    return srv.his_read(row["id"], row["range"])
                if op == "watchSub":
                    if "lease" not in meta:  # lease.millis() on null (nhaystack server/NHServer.java:238)
                        return err_grid("java.lang.NullPointerException", v)
                    wid = meta.get("watchId") or str(uuid.uuid4())  # a BUuid (nhaystack NHWatch.java:44)
                    lease_ms = float(str(meta["lease"]).rstrip("ms"))
                    w = srv.watches.setdefault(wid, {"ids": set(), "lease": lease_ms, "closed": False})
                    w["expires"] = time.time() + lease_ms / 1000
                    out = []
                    for r in rows:
                        t = srv.find(r["id"])
                        if isinstance(t, Comp):
                            w["ids"].add(r["id"].lstrip("@"))
                            out.append({"id": ("ref", srv.comp_id(t)), "curVal": srv.rec(t).get("curVal"), "curStatus": "ok"})
                    return grid(out, {"watchId": wid, "lease": ("num", lease_ms, "ms")}, v)
                if op in ("watchPoll", "watchUnsub"):
                    w = srv.watches.get(meta.get("watchId"))
                    if w is None or w["closed"] or w["expires"] < time.time():
                        if op == "watchUnsub":
                            return grid([], ver=v)  # silently ignored (haystack-java HStdOps.java:226-233)
                        return err_grid(f"Watch {meta.get('watchId')} is closed.", v)  # nhaystack NHWatch.java:96-101
                    if op == "watchUnsub":
                        if "close" in meta:
                            w["closed"] = True
                        return grid([], ver=v)
                    w["expires"] = time.time() + w["lease"] / 1000  # each poll renews the lease (NHWatch.java:107)
                    return grid([{"id": ("ref", i), "curVal": srv.rec(srv.find(i)).get("curVal"), "curStatus": "ok"}
                                 for i in sorted(w["ids"])], {"watchId": meta["watchId"]}, v)
                if op in ("pointWrite", "invokeAction", "hisWrite", "extended", "alarmAck"):
                    # these change the station, whatever the method (pointWrite: haystack-java HStdOps.java:275-298)
                    if op == "pointWrite" and not (rows and "level" in rows[0]):
                        return grid([{"level": ("num", float(i), None), "levelDis": f"level {i}"} for i in range(1, 18)], ver=v)
                    srv.writes.append(f"{op} {rows}")
                    return grid([], ver=v)
                return err_grid(f"Unknown op: {op}", v)

            def nav(self, nav_id):
                """nhaystack server/Nav.java:90-99 (roots 312-331, slot 334-404, his 406-443, sep 459-548)."""
                v = srv.ver
                if nav_id is None:
                    return grid([{"navId": "slot:/", "dis": "ComponentSpace"}, {"navId": "his:/", "dis": "HistorySpace"},
                                 {"navId": "sep:/", "dis": "Site"}], ver=v)
                if nav_id.startswith("his:/"):
                    if nav_id == "his:/":
                        return grid([{"navId": f"his:/{srv.station}", "dis": srv.station, "stationName": srv.station}], ver=v)
                    # histories linked to a point are served as that point (readme §2.1) unless showLinkedHistories
                    return grid([srv.his_rec(n) for n in srv.shown_histories()], ver=v)
                if nav_id.startswith("sep:/"):
                    sites = sorted({c.sep.split("/")[0] for c in srv.comps if c.sep})
                    parts = [p for p in nav_id[5:].split("/") if p]
                    if not parts:
                        return grid([{"navId": f"sep:/{s}", "id": ("ref", "S." + s), "dis": s, "navName": s, "site": MARK}
                                     for s in sites], ver=v)
                    if len(parts) == 1:
                        eqs = sorted({c.sep.split("/")[1] for c in srv.comps if c.sep and c.sep.startswith(parts[0] + "/")})
                        return grid([{"navId": f"sep:/{parts[0]}/{e}", "id": ("ref", f"S.{parts[0]}.{e}"), "dis": e,
                                      "navName": e, "equip": MARK} for e in eqs], ver=v)
                    return grid([srv.rec(c) for c in srv.comps if c.sep and c.sep.startswith(f"{parts[0]}/{parts[1]}/")], ver=v)
                if nav_id.startswith("slot:/"):
                    base = nav_id[len("slot:"):].rstrip("/")
                    if any(c.slot == base for c in srv.comps):
                        return grid([], ver=v)  # a point's extensions aren't modelled
                    kids, out = {}, []
                    for c in srv.comps:
                        if c.slot.startswith(base + "/"):
                            head = c.slot[len(base) + 1:].split("/")[0]
                            kids.setdefault(head, []).append(c)
                    for head, cs in sorted(kids.items()):
                        path = f"{base}/{head}"
                        leaf = next((c for c in cs if c.slot == path), None)
                        if leaf is not None:  # a point has child components (its extensions), so a navId too
                            # (Nav.java:373-377); its id is always the slot-path ref (Nav.java:388)
                            out.append({**srv.rec(leaf), "navId": "slot:" + path, "id": ("ref", "C." + from_niagara(path.strip("/")))})
                        else:  # a folder that isn't a point: dis, axType, slot paths, id (Nav.java:369-390)
                            out.append({"navId": "slot:" + path, "dis": head, "axType": "baja:Folder",
                                        "axSlotPath": "slot:" + path, "n4SlotPath": "slot:" + path,
                                        "id": ("ref", "C." + from_niagara(path.strip("/")))})
                    return grid(out, ver=v)
                return err_grid(f"Cannot lookup nav for {nav_id}", v)

        return H


def _zinc_meta(line: str) -> list[str]:
    out, cur, q = [], "", False
    for ch in line:
        if ch == '"':
            q = not q
        if ch == " " and not q:
            if cur:
                out.append(cur)
            cur = ""
            continue
        cur += ch
    if cur:
        out.append(cur)
    return [p for p in out if not p.startswith("ver:")]


# ------------------------------------------------------------------ oBIX

NS = 'xmlns="http://obix.org/ns/schema/1.0"'


class ObixPoint:
    def __init__(self, path, kind="real", val=0.0, unit=None, display_name=None, display=None, facets=None,
                 history=None, tz="America/New_York"):
        self.path, self.kind, self.val, self.unit = path, kind, val, unit  # path under config/, e.g. Drivers/BacnetNetwork/AHU1/points/SAT
        self.display_name, self.display, self.facets = display_name, display, dict(facets or {})
        self.history, self.tz = history, tz  # [(epoch, value)] or None


def _esc(s) -> str:
    return str(s).replace("&", "&amp;").replace('"', "&quot;").replace("<", "&lt;")


class ObixStandIn:
    """A Niagara-oBIX-like server at /obix/. Basic auth (oBIX REST §2.4 cites RFC 2617). Lobby with about
    and watchService (oBIX 1.1 §5); `config` and `histories` children are Niagara's layout (unverified)."""

    def __init__(self, user="reader", password="obix-pw", points=None, station="demoStation", delay=0.0,
                 lease_s=60.0, server_name="demoStation", lease_put_status=200, failing_ops=(),
                 gone_display="watch {wid} has expired", raw=None, op_delay=None, tls=None):
        self.user, self.password, self.station = user, password, station
        # a station may refuse the lease PUT (a read-only account: 403) or fail a watch op (HTTP 500)
        self.lease_put_status, self.failing_ops = lease_put_status, set(failing_ops)
        # an expired watch is a BadUriErr (oBIX 1.1 §12.4.5); its display text is the server's own wording, not
        # from any source (Tridium's isn't known): tests vary it
        self.gone_display = gone_display
        self.raw = dict(raw or {})  # path -> an answer served as is (a test's odd object)
        self.op_delay = dict(op_delay or {})  # watch op -> seconds it takes to answer (a slow JACE)
        self.points: list[ObixPoint] = list(points or [])
        self.delay, self.lease_s, self.server_name = delay, lease_s, server_name
        self.watches: dict[str, dict] = {}
        self.writes: list[str] = []
        self.requests: list[tuple[str, str]] = []
        self.httpd, self.base = _listen(self._handler(), tls)
        self.url = self.base + "/obix/"
        threading.Thread(target=self.httpd.serve_forever, daemon=True).start()

    def stop(self):
        self.httpd.shutdown()
        self.httpd.server_close()

    def open_watches(self) -> list[str]:
        now = time.time()
        return [w for w, x in self.watches.items() if x["expires"] > now and not x["deleted"]]

    def value_xml(self, p: ObixPoint, href: str, name=True) -> str:
        """A value object with its facets as attributes (oBIX 1.1 §4.2.7)."""
        a = f' name="{_esc(p.path.rsplit("/", 1)[-1])}"' if name else ""
        a += f' href="{href}"'
        if p.val is not None:
            a += f' val="{_esc(str(p.val).lower() if isinstance(p.val, bool) else p.val)}"'
        if p.unit:
            a += f' unit="obix:units/{p.unit}"'
        if p.display_name:
            a += f' displayName="{_esc(p.display_name)}"'
        if p.display:
            a += f' display="{_esc(p.display)}"'
        for k, v in p.facets.items():
            a += f' {k}="{_esc(v)}"'
        return f"<{p.kind}{a}/>"

    def _handler(self):
        srv = self

        class H(BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def send(self, code, xml: str, headers=None):
                data = xml.encode()
                self.send_response(code)
                self.send_header("Content-Type", "text/xml")
                self.send_header("Content-Length", str(len(data)))
                for k, v in (headers or {}).items():
                    self.send_header(k, v)
                self.end_headers()
                try:
                    self.wfile.write(data)
                except (BrokenPipeError, ConnectionResetError):
                    pass  # the client gave up waiting (a test of its time limit)

            def ok(self) -> bool:
                if self.headers.get("Authorization") == "Basic " + base64.b64encode(f"{srv.user}:{srv.password}".encode()).decode():
                    return True
                self.send(401, "", {"WWW-Authenticate": 'Basic realm="Niagara"'})
                return False

            def body(self) -> str:
                return self.rfile.read(int(self.headers.get("Content-Length") or 0)).decode()

            def do_GET(self):
                if srv.delay:
                    time.sleep(srv.delay)
                srv.requests.append(("GET", self.path))
                if not self.ok():
                    return
                p = urllib.parse.unquote(self.path)
                if p in srv.raw:
                    return self.send(200, srv.raw[p])
                if p == "/obix/":  # the lobby (oBIX 1.1 §5.1)
                    return self.send(200, f'<obj {NS} is="obix:Lobby" href="/obix/"><ref name="about" href="about/" is="obix:About"/>'
                                          '<op name="batch" href="batch/" in="obix:BatchIn" out="obix:BatchOut"/>'
                                          '<ref name="watchService" href="watchService/" is="obix:WatchService"/>'
                                          '<ref name="config" href="config/"/><ref name="histories" href="histories/"/></obj>')
                if p == "/obix/about/":  # oBIX 1.1 §5.2
                    return self.send(200, f'<obj {NS} is="obix:About" href="/obix/about/"><str name="obixVersion" val="1.0"/>'
                                          f'<str name="serverName" val="{srv.server_name}"/><abstime name="serverTime" val="2026-12-22T10:00:00.000-05:00"/>'
                                          '<str name="vendorName" val="Tridium"/><uri name="vendorUrl" val="http://www.tridium.com/"/>'
                                          '<str name="productName" val="Niagara 4"/><str name="productVersion" val="4.10.1.36"/>'
                                          '<str name="tz" val="America/New_York"/></obj>')
                if p == "/obix/watchService/":  # oBIX 1.1 §12.3
                    return self.send(200, f'<obj {NS} is="obix:WatchService" href="/obix/watchService/"><op name="make" href="make/" in="obix:Nil" out="obix:Watch"/></obj>')
                if p.startswith("/obix/watchService/") and p.count("/") >= 4:
                    wid = p.split("/")[3]
                    w = srv.watches.get(wid)
                    if w is None or w["deleted"] or w["expires"] < time.time():  # oBIX 1.1 §12.4.5: BadUriErr
                        return self.send(200, f'<err {NS} is="obix:BadUriErr" display="{_esc(srv.gone_display.format(wid=wid))}"/>')
                    return self.send(200, self.watch_xml(wid))
                if p.startswith("/obix/config/"):
                    return self.config(p[len("/obix/config/"):])
                if p.startswith("/obix/histories/"):
                    return self.histories(p[len("/obix/histories/"):])
                if p.startswith("/obix/ranges/"):  # an enum/bool range (oBIX 1.1 §4.2.7.7)
                    names = p.rstrip("/").rsplit("/", 1)[-1].split(",")
                    return self.send(200, f'<list {NS} is="obix:Range" href="{p}">' + "".join(
                        f'<obj name="{n}" displayName="{n.title()}"/>' for n in names) + "</list>")
                return self.send(200, f'<err {NS} is="obix:BadUriErr" display="no such object {_esc(p)}"/>')

            def config(self, rel: str):
                rel = rel.strip("/")
                for pt in srv.points:
                    if pt.path == rel:
                        return self.send(200, srv.value_xml(pt, "/obix/config/" + pt.path + "/").replace(f"<{pt.kind} ", f"<{pt.kind} {NS} ", 1))
                kids = {}
                for pt in srv.points:
                    if rel == "" or pt.path.startswith(rel + "/"):
                        rest = pt.path[len(rel) + 1:] if rel else pt.path
                        kids.setdefault(rest.split("/")[0], []).append(pt)
                if not kids:
                    return self.send(200, f'<err {NS} is="obix:BadUriErr" display="no such object"/>')
                inner = ""
                for head, pts in sorted(kids.items()):
                    path = f"{rel}/{head}".strip("/")
                    leaf = next((x for x in pts if x.path == path), None)
                    inner += srv.value_xml(leaf, head + "/") if leaf else f'<ref name="{head}" href="{head}/" display="{head}"/>'
                self.send(200, f'<obj {NS} href="/obix/config/{rel + "/" if rel else ""}">{inner}</obj>')

            def histories(self, rel: str):
                hp = [pt for pt in srv.points if pt.history is not None]
                parts = [x for x in rel.split("/") if x]
                if not parts:
                    return self.send(200, f'<obj {NS} href="/obix/histories/"><ref name="{srv.station}" href="{srv.station}/"/></obj>')
                if len(parts) == 1:
                    return self.send(200, f'<obj {NS} href="/obix/histories/{srv.station}/">' + "".join(
                        f'<ref name="{pt.path.rsplit("/", 1)[-1]}" href="{pt.path.rsplit("/", 1)[-1]}/" is="obix:History"/>' for pt in hp) + "</obj>")
                pt = next((x for x in hp if x.path.rsplit("/", 1)[-1] == parts[1]), None)
                if pt is None:
                    return self.send(200, f'<err {NS} is="obix:BadUriErr"/>')
                href = f"/obix/histories/{srv.station}/{parts[1]}/"
                first = pt.history[0][0] if pt.history else None
                last = pt.history[-1][0] if pt.history else None
                z = ZoneInfo(pt.tz)
                at = (lambda t: datetime.fromtimestamp(t, z).isoformat(timespec="milliseconds"))
                return self.send(200, f'<obj {NS} is="obix:History" href="{href}"><int name="count" val="{len(pt.history)}"/>'
                                      + (f'<abstime name="start" val="{at(first)}" tz="{pt.tz}"/><abstime name="end" val="{at(last)}" tz="{pt.tz}"/>' if first else "")
                                      + f'<str name="tz" val="{pt.tz}"/><op name="query" href="query/" in="obix:HistoryFilter" out="obix:HistoryQueryOut"/></obj>')

            def watch_xml(self, wid):
                w = srv.watches[wid]
                return (f'<obj {NS} is="obix:Watch" href="/obix/watchService/{wid}/">'
                        f'<reltime name="lease" href="lease/" val="PT{int(w["lease"])}S" writable="true"/>'
                        '<op name="add" href="add/" in="obix:WatchIn" out="obix:WatchOut"/><op name="remove" href="remove/" in="obix:WatchIn"/>'
                        '<op name="pollChanges" href="pollChanges/" out="obix:WatchOut"/><op name="pollRefresh" href="pollRefresh/" out="obix:WatchOut"/>'
                        '<op name="delete" href="delete/"/></obj>')

            def watch_out(self, wid, only_changed):
                w = srv.watches[wid]
                vals = ""
                for href in sorted(w["hrefs"]):
                    pt = next((x for x in srv.points if "/obix/config/" + x.path + "/" == href or x.path + "/" == href.split("config/")[-1]), None)
                    if pt is None:
                        vals += f'<err href="{href}" is="obix:BadUriErr"/>'
                        continue
                    if only_changed and w["seen"].get(href) == pt.val:
                        continue
                    w["seen"][href] = pt.val
                    vals += srv.value_xml(pt, href, name=False)
                return f'<obj {NS} is="obix:WatchOut"><list name="values" of="obix:obj">{vals}</list></obj>'

            def do_POST(self):
                if srv.delay:
                    time.sleep(srv.delay)
                srv.requests.append(("POST", self.path))
                if not self.ok():
                    return
                p, body = urllib.parse.unquote(self.path), self.body()
                if p == "/obix/watchService/make/":  # oBIX 1.1 §12.3
                    wid = f"w{len(srv.watches) + 1}"
                    srv.watches[wid] = {"lease": srv.lease_s, "expires": time.time() + srv.lease_s, "hrefs": set(),
                                        "seen": {}, "deleted": False}
                    return self.send(200, self.watch_xml(wid))
                if p.startswith("/obix/watchService/w"):
                    wid, op = p.split("/")[3], p.rstrip("/").rsplit("/", 1)[-1]
                    w = srv.watches.get(wid)
                    if w is None or w["deleted"] or w["expires"] < time.time():
                        return self.send(200, f'<err {NS} is="obix:BadUriErr" display="{_esc(srv.gone_display.format(wid=wid))}"/>')
                    if op in srv.failing_ops:
                        return self.send(500, "")
                    time.sleep(srv.op_delay.get(op, 0))
                    w["expires"] = time.time() + w["lease"]  # each op resets the lease timer (oBIX 1.1 §12.4.5)
                    if op == "add":
                        hrefs = re.findall(r'<uri val="([^"]+)"', body)
                        w["hrefs"].update(hrefs)
                        w["seen"] = {k: v for k, v in w["seen"].items() if k not in hrefs}
                        return self.send(200, self.watch_out(wid, True))
                    if op == "remove":
                        return self.send(200, f"<obj {NS}/>")
                    if op in ("pollChanges", "pollRefresh"):
                        return self.send(200, self.watch_out(wid, op == "pollChanges"))
                    if op == "delete":
                        w["deleted"] = True
                        return self.send(200, f"<obj {NS} null=\"true\"/>")
                if p.startswith("/obix/histories/") and p.endswith("/query/"):
                    return self.query(p, body)
                srv.writes.append(f"POST {p}")  # invoking anything else may change the station
                return self.send(200, f'<err {NS} is="obix:UnsupportedErr"/>')

            def query(self, p, body):
                """HistoryFilter: limit, start, end - both inclusive (oBIX 1.1 §14.2.1); HistoryQueryOut (§14.2.2)."""
                name = p.split("/")[4]
                pt = next(x for x in srv.points if x.history is not None and x.path.rsplit("/", 1)[-1] == name)
                lim = int((re.search(r'name="limit" val="(\d+)"', body) or [0, "1000"])[1])
                s = re.search(r'name="start" val="([^"]+)"', body)
                e = re.search(r'name="end" val="([^"]+)"', body)
                lo = datetime.fromisoformat(s[1].replace("Z", "+00:00")).timestamp() if s else float("-inf")
                hi = datetime.fromisoformat(e[1].replace("Z", "+00:00")).timestamp() if e else float("inf")
                recs = [(t, v) for t, v in pt.history if lo <= t <= hi][:lim]
                z = ZoneInfo(pt.tz)
                data = "".join(f'<obj><abstime name="timestamp" val="{datetime.fromtimestamp(t, z).isoformat(timespec="milliseconds")}" tz="{pt.tz}"/>'
                               f'<real name="value" val="{v}"/></obj>' for t, v in recs)
                return self.send(200, f'<obj {NS} is="obix:HistoryQueryOut"><int name="count" val="{len(recs)}"/>'
                                      f'<list name="data" of="obix:HistoryRecord">{data}</list></obj>')

            def do_PUT(self):
                srv.requests.append(("PUT", self.path))
                if not self.ok():
                    return
                p, body = urllib.parse.unquote(self.path), self.body()
                if p.startswith("/obix/watchService/w") and p.endswith("/lease/"):  # oBIX 1.1 §12.4.5
                    if srv.lease_put_status != 200:
                        return self.send(srv.lease_put_status, "")
                    wid = p.split("/")[3]
                    m = re.search(r'val="PT(\d+)S"', body)
                    if wid in srv.watches and m:
                        srv.watches[wid]["lease"] = float(m[1])
                        srv.watches[wid]["expires"] = time.time() + float(m[1])
                        return self.send(200, f'<reltime {NS} href="{p}" val="PT{m[1]}S"/>')
                srv.writes.append(f"PUT {p}")
                return self.send(200, f"<obj {NS}/>")

            def do_DELETE(self):
                srv.requests.append(("DELETE", self.path))
                srv.writes.append(f"DELETE {self.path}")
                self.send(200, f"<obj {NS}/>")

        return H


def series(start: float, step: float, n: int, f=lambda i: 50.0 + i) -> list[tuple[float, float]]:
    return [(start + i * step, f(i)) for i in range(n)]


def now_floor(step: float = 900) -> float:
    return (time.time() // step) * step


def example_station(mode="n4-scram", **kw) -> NHaystackStandIn:
    """A small station: points under a BACnet device with no site/equip tags (the usual case), one
    hand-tagged point, one in a site-equip tree, a point whose tz isn't Olson, and a history-only log."""
    t0 = now_floor() - 3 * 86400 + 900  # the last record is the current quarter hour: "yesterday" is whole from midnight on
    comps = [
        Comp("/Drivers/BacnetNetwork/AHU$201/points/SupplyAirTemp", unit="°F", his=series(t0, 900, 3 * 96), cur_val=55.0,
             facets={"minVal": ("num", -40.0, None), "maxVal": ("num", 250.0, None), "precision": ("num", 1.0, None)}),
        Comp("/Drivers/BacnetNetwork/AHU$201/points/FanStatus", kind="Bool", enum="off,on", his=series(t0, 900, 3 * 96, lambda i: i % 2 == 0),
             cov=True, ax_type="control:BooleanPoint", cur_val=True),
        Comp("/Drivers/BacnetNetwork/AHU$201/points/Mode", kind="Str", enum="auto,occupied,unoccupied",
             ax_type="control:EnumWritable", writable=True, cur_val="auto"),
        Comp("/Drivers/BacnetNetwork/VAV$2d3/points/ZoneTemp", unit="°F", his=series(t0, 900, 3 * 96, lambda i: 70.0),
             tags={"zone": True, "air": True, "temp": True, "sensor": True}, cur_val=70.0),
        Comp("/Building/Floor1/AHU$2d2/SAT", unit="°F", his=series(t0, 900, 3 * 96), cur_val=56.0, sep="Building-1/AHU-2/SAT",
             tags={"siteRef": ("ref", "S.Building-1"), "equipRef": ("ref", "S.Building-1.AHU-2"), "discharge": True,
                   "air": True, "temp": True, "sensor": True}),
        Comp("/Drivers/BacnetNetwork/Boiler/points/HWS", unit="°F", tz=None, his=series(t0, 900, 96), cur_val=160.0),
    ]
    return NHaystackStandIn(mode=mode, comps=comps,
                            histories={"AuditHistory": ("New_York", [(t0 + 60, "login")]),
                                       "OAT_Log": ("New_York", series(t0, 3600, 72, lambda i: 30.0 + i % 10))}, **kw)


def example_obix(**kw) -> ObixStandIn:
    t0 = now_floor() - 2 * 86400
    pts = [
        ObixPoint("Drivers/BacnetNetwork/AHU$201/points/SupplyAirTemp", "real", 55.2, "fahrenheit", "Supply Air Temp",
                  "55.2 °F {ok}", {"precision": "1", "min": "-40", "max": "250", "status": "ok"}, history=series(t0, 900, 2 * 96)),
        ObixPoint("Drivers/BacnetNetwork/AHU$201/points/FanStatus", "bool", True, None, "Fan Status", "On {ok}",
                  {"range": "/obix/ranges/off,on/", "trueText": "On", "falseText": "Off"}),
        ObixPoint("Drivers/BacnetNetwork/AHU$201/points/Mode", "enum", "occupied", None, "Mode", "Occupied",
                  {"range": "/obix/ranges/auto,occupied,unoccupied/"}),
        ObixPoint("Drivers/LonNetwork/Meter$203/points/kWh", "real", 1234.5, "kilowatt_hour", "Main kWh", "1234.5 kWh",
                  history=series(t0, 3600, 48, lambda i: 1000.0 + i)),
    ]
    return ObixStandIn(points=pts, **kw)


class Station:
    """One origin serving both routes, as a station does: /obix/... to an ObixStandIn's handler and
    everything else to an NHaystackStandIn's (each keeps its own state, writes and watches)."""

    def __init__(self, hay: NHaystackStandIn, obix: ObixStandIn, tls=None):
        self.hay, self.obix = hay, obix
        oh, hh = obix.httpd.RequestHandlerClass, hay.httpd.RequestHandlerClass

        class D(BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def _go(self, m):
                self.__class__ = oh if self.path.startswith("/obix") else hh
                getattr(self, "do_" + m)()

            def do_GET(self):
                self._go("GET")

            def do_POST(self):
                self._go("POST")

            def do_PUT(self):
                self._go("PUT")

            def do_DELETE(self):
                self._go("DELETE")

        self.httpd, self.url = _listen(D, tls)
        threading.Thread(target=self.httpd.serve_forever, daemon=True).start()

    @property
    def writes(self):
        return self.hay.writes + self.obix.writes

    def open_watches(self):
        return self.hay.open_watches() + self.obix.open_watches()

    def stop(self):
        self.httpd.shutdown()
        self.httpd.server_close()
        self.hay.stop()
        self.obix.stop()
