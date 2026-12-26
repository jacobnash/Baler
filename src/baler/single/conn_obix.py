"""oBIX connector (baler.single.fieldconn): points and histories of an oBIX server read over HTTP(S).

Settings: `url` (the lobby or any base, e.g. https://jace.example/obix/), `username` (optional, HTTP
Basic; the password is a secret), `items` (`href | point | unit`, an href relative to `url`).
HTTPS is always verified (baler.single.tlspin): a station's self-signed certificate is refused, with its
SHA-256 fingerprint, until an admin accepts that fingerprint for this connection
(POST /connectors/sources/<id>/pin, audited); it is kept as `tls_pin` and only that certificate is
accepted after. The old `verify_tls: false` is not honoured: such a connection is refused like any other
until a fingerprint is accepted.
An href ending in `**` is everything under it: `config/Drivers/** | jace` reads every value object
in that tree (and `histories/** | log` every history), each a point named from its path, found again
once a day (at most WALK_REQUESTS GETs and WALK_POINTS objects a walk). `watch` reads values through
one oBIX watch (oBIX 1.1 §12) instead of a GET each: Baler makes it, writes its lease (`lease_s`, the
only write this connector makes, to the watch it made itself; a station that refuses it, as it may for a
read-only account, keeps its own lease and the PUT isn't tried again) and asks for changes each poll; a
watch the station dropped (BadUriErr, §12.4.5) is made again, and a watch Baler made but couldn't use is
deleted, never left open. `since` (a date) bounds how far back a new
history is read; without it a history is read from its first record.

Late records (a JACE that uploads a history late): each poll reads a history from its newest record
held less `overlap_s` (default 0, as before; at most 7 days). Records inserted further back are found by
the daily re-check (`recheck`, run by baler.single.fieldconn once a day): for each history, one ranged
query over the last `recheck_days` days (default 7, 0 turns it off; paged at LIMIT records, as many
pages as the window and the history's interval need, at most RECHECK_MAX_PAGES), its records counted per UTC day against what Baler holds; the records of the days
that grew are written, the others not. At most RECHECK_REQUESTS queries and RECHECK_SECONDS a day per
connection; the histories past that are checked the next day, from where it stopped.

Each point's identification fields are kept on its record the first time it is read: its display
name, name and display string, href and contract, unit, the names of its range (enum states, or a
bool's false/true text), min, max and precision, and where it sits (niagaraParent, and under
Drivers/ its niagaraNetwork and niagaraDevice). Tested only against stand-ins built from public
sources (tests/niagara_standins.py, todo/niagara-notes.md).

An item is either a value object (real, int, bool, str, enum, abstime) or a history (an object with a
`query` op, obix:History). A value is written at the time it was read, in UTC, once a poll (oBIX
values carry no timestamp; a time the server couldn't be reached has none). A history is queried
from the newest record held (HistoryFilter start), so every record is read once, across restarts and
outages alike. The unit is the item's, or else the last part of the object's `unit` (obix:units/
fahrenheit gives fahrenheit). An object that answers with an error is a warning on the connection;
the others are still read. Reads only: GET, and POST only to a history's query op.

No library needed (urllib and ElementTree)."""

from __future__ import annotations

import base64
import math
import time
import urllib.error
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET
from datetime import datetime, timedelta, timezone
from typing import ClassVar

from baler.single import fieldconn, tlspin

TIMEOUT = 15.0
LIMIT = 1000  # records a history query
MAX_QUERIES = 10
RECHECK_REQUESTS = 300  # history queries a daily re-check may send, per connection
RECHECK_SECONDS = 60  # and how long it may take (it runs in the poll); the rest goes on next time from its cursor
RECHECK_MAX_PAGES = 60  # pages of one history in one re-check (60,000 records)
MAX_OVERLAP_S = 7 * 86400
MAX_RECHECK_DAYS = 31
WALK_REQUESTS = 200
WALK_POINTS = 2000
REDISCOVER_S = 86400
MAX_BYTES = 16 * 1024 * 1024
VALUES = ("real", "int", "bool", "str", "enum", "abstime", "reltime", "uri", "date", "time")


def _local(tag: str) -> str:
    return tag.rsplit("}", 1)[-1]


def _value(el):
    if el.get("null") == "true" or el.get("val") is None:
        return None
    kind, v = _local(el.tag), el.get("val")
    if kind == "real":
        return float(v)
    if kind == "int":
        return int(v)
    if kind == "bool":
        return v == "true"
    return v


def _ts(text: str) -> float:
    """An oBIX abstime (ISO 8601 with its offset) as epoch seconds."""
    dt = datetime.fromisoformat(text.strip().replace("Z", "+00:00"))
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.timestamp()


def _abstime(epoch: float) -> str:
    return datetime.fromtimestamp(epoch, timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z")


def _records(res) -> list[tuple[float, object]]:
    """The (epoch s, value) records of a HistoryQueryOut (oBIX 1.1 §14.2.2)."""
    data = next((e for e in res if e.get("name") == "data"), None)
    recs = []
    for rec in (list(data) if data is not None else []):
        ts = next((e.get("val") for e in rec if e.get("name") == "timestamp"), None)
        val = next((e for e in rec if e.get("name") == "value"), None)
        if ts is not None and val is not None:
            recs.append((_ts(ts), _value(val)))
    return recs


class ObixError(RuntimeError):
    """An oBIX err (its contract in `contract`, e.g. obix:BadUriErr) or an HTTP error (`status`)."""

    def __init__(self, msg: str, contract: str | None = None, status: int | None = None):
        super().__init__(msg)
        self.contract, self.status = contract or "", status

    def bad_uri(self) -> bool:
        """The object isn't there (oBIX 1.1 §12.4.5: a watch the server dropped), by the err's contract, not its
        display text, which is the server's own wording."""
        return "obix:BadUriErr" in self.contract.split() or self.status == 404


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    """A redirect is refused, not followed: urllib would carry the Authorization header to wherever
    it points, another host included."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        raise ObixError(f"{req.full_url} redirected ({code}) to {newurl}: not followed (point the connection at "
                        "the address that answers)")


PIN_HOW = ("If the station's owner confirms this fingerprint, an admin can accept it for this connection "
           "(Accept certificate, or POST /connectors/sources/<id>/pin {\"fingerprint\": ...}).")


class OBIX:
    kind, title = "obix", "oBIX"
    secrets = ("password",)
    target = ("url",)
    scope = ("url", "items", "since")
    fields: ClassVar[list[dict]] = [
        {"name": "url", "label": "Server", "type": "text", "placeholder": "https://jace.example/obix/"},
        {"name": "username", "label": "User (optional)", "type": "text"},
        {"name": "password", "label": "Password", "type": "secret"},
        {"name": "items", "label": "Objects (href | point | unit; a history is read from its records)", "type": "lines",
         "placeholder": "config/AHU1/SAT/ | ahu1-sat | °F"},
        {"name": "overlap_s", "label": "Re-read before the newest record (s)", "type": "number", "placeholder": "0",
         "help": "each poll reads a history again from this long before its newest record held (late uploads)"},
        {"name": "recheck_days", "label": "Daily re-check of the last (days)", "type": "number", "placeholder": "7",
         "help": "once a day, records counted per day on the station against what is held; days that grew are read again (0: off)"},
        {"name": "watch", "label": "Read values through a watch", "type": "bool", "default": False,
         "help": "one request a poll instead of one an object; Baler sets the watch's lease (its only write)"},
        {"name": "lease_s", "label": "Watch lease (s)", "type": "number", "placeholder": "300"},
        {"name": "since", "label": "History from (date, optional)", "type": "text", "placeholder": "2026-01-01"},
    ]

    pins_tls = True  # an admin may accept a station's own certificate (POST /connectors/sources/<id>/pin)

    @staticmethod
    def available():
        return None

    def check(self, s: dict) -> dict:
        url = str(s.get("url") or "").strip()
        if not url.startswith(("http://", "https://")):
            raise ValueError("url is the server's oBIX base, http(s)://host/obix/")
        fieldconn.no_password_in(url)
        if not url.endswith("/"):
            url += "/"
        its = fieldconn.items(s.get("items") or [])
        if not its:
            raise ValueError("list the objects to read (browse the server to find them)")
        out = {"url": url, "username": str(s.get("username") or "").strip(), "items": its,
               "watch": s.get("watch") is True, "lease_s": max(30, min(3600, int(s.get("lease_s") or 300))),
               "overlap_s": fieldconn.whole(s.get("overlap_s"), "overlap_s", 0, MAX_OVERLAP_S, 0),
               "recheck_days": fieldconn.whole(s.get("recheck_days"), "recheck_days", 0, MAX_RECHECK_DAYS, 7)}
        if s.get("since"):
            try:
                out["since"] = datetime.fromisoformat(str(s["since"]).strip()).date().isoformat()
            except ValueError:
                raise ValueError("since is a date, YYYY-MM-DD") from None
        for it in its:
            self._href(out, it["address"].removesuffix("**"))  # the password goes to this server only
        return out

    # --- HTTP
    def _href(self, s, href: str) -> str:
        return self._same(s, urllib.parse.urljoin(s["url"], href))

    @staticmethod
    def _same(s, url: str) -> str:
        """`url`, if it is on the connection's own server (scheme, host and port): the password goes nowhere else."""
        a, b = urllib.parse.urlsplit(url), urllib.parse.urlsplit(s["url"])
        if (a.scheme, a.hostname, a.port) != (b.scheme, b.hostname, b.port) or a.username or a.password:
            raise ValueError(f"{url!r} is on another server than {s['url']}")
        return url

    def _call(self, s, secrets, url: str, body: bytes | None = None, method: str | None = None):
        try:
            self._same(s, url)  # every url, the server's own links included
        except ValueError as exc:
            raise ObixError(str(exc)) from None
        headers = {"Accept": "text/xml, application/xml"}
        if body is not None:
            headers["Content-Type"] = "text/xml"
        if s.get("username"):
            tok = base64.b64encode(f"{s['username']}:{secrets.get('password') or ''}".encode()).decode()
            headers["Authorization"] = f"Basic {tok}"
        req = urllib.request.Request(url, data=body, method=method or ("POST" if body is not None else "GET"), headers=headers)
        # verified, or pinned to the fingerprint an admin accepted; never unchecked (tlspin)
        opener = urllib.request.build_opener(_NoRedirect, tlspin.Handler(s.get("tls_pin"), PIN_HOW))
        try:
            with opener.open(req, timeout=TIMEOUT) as resp:
                raw = resp.read(MAX_BYTES + 1)
        except urllib.error.HTTPError as exc:
            raise ObixError(f"HTTP {exc.code} from {url}", status=exc.code) from None
        except urllib.error.URLError as exc:
            refused = tlspin.unwrap(exc)
            if refused is None:
                raise
            if s.get("verify_tls") is False and not s.get("tls_pin"):  # a connection saved before pinning existed
                raise tlspin.CertRefused("This connection had certificate checking turned off (verify_tls: false); that is "
                                         f"no longer honoured: it stays refused until a fingerprint is accepted. {refused}",
                                         refused.presented) from None
            raise refused from None
        if len(raw) > MAX_BYTES:
            raise ObixError(f"{url} answered more than {MAX_BYTES // 1024 // 1024} MB")
        try:
            root = ET.fromstring(raw)
        except ET.ParseError as exc:
            raise ObixError(f"{url} didn't answer oBIX XML ({exc})") from None
        if _local(root.tag) == "err":
            raise ObixError(f"{url}: {root.get('display') or root.get('is') or 'err'}", contract=root.get("is"))
        return root

    # --- what is read: items, with `**` lines found by walking the tree
    def _walk(self, s, secrets, root_href: str) -> tuple[list, list]:
        start = self._href(s, root_href)
        queue, seen, found, notes, used = [start], {start}, [], [], 0
        while queue and used < WALK_REQUESTS and len(found) < WALK_POINTS:
            url = queue.pop(0)
            used += 1
            try:
                root = self._call(s, secrets, url)
            except ObixError as exc:
                notes.append(str(exc)[:200])
                continue
            for el in root:
                if el.get("href") is None:
                    continue
                u = urllib.parse.urljoin(url, el.get("href"))
                if not u.startswith(start) or u == url:
                    continue
                if _local(el.tag) in VALUES or "obix:History" in (el.get("is") or ""):
                    found.append(u[len(s["url"]):])
                elif u not in seen:
                    seen.add(u)
                    queue.append(u)
        if queue or len(found) >= WALK_POINTS:
            notes.append(f"{root_href}: the walk stopped at {len(found)} objects, {used} requests")
        return found, notes

    def _items(self, s, secrets, state: dict, errors: dict) -> list[dict]:
        out, cache = [], state.setdefault("expanded", {})
        for it in s["items"]:
            if not it["address"].endswith("**"):
                out.append(it)
                continue
            root = it["address"].removesuffix("**")
            got = cache.get(it["address"])
            if got is None or time.time() - got["at"] > REDISCOVER_S:
                hrefs, notes = self._walk(s, secrets, root)
                if notes:
                    errors[it["point"]] = "; ".join(notes)[:300]
                got = cache[it["address"]] = {"at": time.time(), "hrefs": hrefs}
            for h in got["hrefs"]:
                rel = ".".join(urllib.parse.unquote(p.replace("$", "%")) for p in h[len(root):].strip("/").split("/"))
                out.append({"address": h, "point": fieldconn.point_name(f"{it['point']}.{rel}"), "unit": it["unit"]})
        return out

    # --- identification fields
    def _meta(self, s, secrets, url: str, el, ranges: dict) -> dict:
        from baler.single import niagara

        rel = url.removeprefix(s["url"])
        tags = {"obixHref": rel, "obixKind": _local(el.tag)}
        if el.get("name"):
            tags["niagaraName"] = urllib.parse.unquote(el.get("name").replace("$", "%"))
        for attr, tag in (("displayName", "dis"), ("display", "niagaraDisplay"), ("is", "obixIs"), ("tz", "tz"),
                          ("unit", "obixUnit")):
            if el.get(attr):
                tags[tag] = el.get(attr)
        if el.get("unit"):
            tags["unit"] = el.get("unit").rsplit("/", 1)[-1]
        if el.get("writable") == "true":
            tags["obixWritable"] = "true"  # what the station says; Baler writes nothing here
        for attr, tag in (("min", "minVal"), ("max", "maxVal"), ("precision", "precision")):
            try:
                tags[tag] = float(el.get(attr))
            except (TypeError, ValueError):
                pass
        if el.get("trueText") or el.get("falseText"):
            tags["enum"] = f"{el.get('falseText') or 'false'},{el.get('trueText') or 'true'}"
        if el.get("range"):
            r = el.get("range")
            if r not in ranges:
                try:
                    root = self._call(s, secrets, urllib.parse.urljoin(url, r))
                    ranges[r] = [e.get("displayName") or e.get("name") for e in root.iter()
                                 if _local(e.tag) == "obj" and e.get("name")]
                except ObixError:
                    ranges[r] = []
            if ranges[r] and "enum" not in tags:
                tags["enum"] = ",".join(ranges[r])
            tags["obixRange"] = r
        desc = next((c.get("val") for c in el if c.get("name") in ("description", "desc")), None)
        if desc:
            tags["description"] = desc
        parts = [urllib.parse.unquote(p.replace("$", "%")) for p in rel.strip("/").split("/") if p]
        path = "/" + "/".join(parts[1:] if parts and parts[0] in ("config", "histories") else parts)
        tags.update(niagara.slot_parts(path))
        return tags

    # --- reading one item
    def _query_href(self, s, url: str, obj) -> str | None:
        for op in obj.iter():
            if _local(op.tag) == "op" and op.get("name") == "query":
                return urllib.parse.urljoin(url, op.get("href") or "query/")
        return None

    def _history(self, s, secrets, url: str, since: float | None) -> list[tuple[float, object]]:
        out: list[tuple[float, object]] = []
        start = since
        for _ in range(MAX_QUERIES):
            flt = '<obj is="obix:HistoryFilter">' + (f'<abstime name="start" val="{_abstime(start)}"/>' if start else "") + \
                  f'<int name="limit" val="{LIMIT}"/></obj>'
            recs = _records(self._call(s, secrets, url, flt.encode()))
            # start is inclusive (oBIX 1.1 §14.2.1): the record at the watermark comes back and is dropped
            new = [r for r in recs if since is None or r[0] > since]
            out.extend(new)
            if new:
                since = max(r[0] for r in new)
            if len(recs) < LIMIT or not new:
                break
            start = since
        return out

    def _drop_watch(self, s, secrets, wurl: str) -> None:
        """Delete a watch Baler made and is not keeping (best effort: the station's lease ends it anyway)."""
        try:
            self._call(s, secrets, urllib.parse.urljoin(wurl, "delete/"), b"<obj/>")
        except ObixError:
            pass

    def _watch(self, s, secrets, state: dict, items: list[dict], meta_for: dict) -> tuple[list, dict]:
        """Values through one watch: (readings, errors). Made, leased and added to when needed. A watch
        Baler made and could not use is deleted again, so a failing poll leaves no watch behind; a lease
        PUT the station refuses (a read-only account) is not fatal: the station's own lease stands."""
        now, got, errors = time.time(), [], {}
        by_href = {self._href(s, it["address"]): it for it in items}
        w = state.get("watch") or {}
        for attempt in (0, 1):
            made = None
            try:
                if not w.get("url") or attempt:
                    lobby = self._call(s, secrets, s["url"])
                    svc = next((urllib.parse.urljoin(s["url"], e.get("href")) for e in lobby if e.get("name") == "watchService"),
                               urllib.parse.urljoin(s["url"], "watchService/"))
                    svc_obj = self._call(s, secrets, svc)
                    make = urllib.parse.urljoin(svc, next((o.get("href") for o in svc_obj.iter()
                                                           if _local(o.tag) == "op" and o.get("name") == "make"), "make/"))
                    wo = self._call(s, secrets, make, b"<obj/>")
                    made = wurl = self._same(s, urllib.parse.urljoin(make, wo.get("href") or ""))
                    lease = next((e for e in wo if e.get("name") == "lease"), None)
                    if lease is not None and not state.get("lease_refused"):
                        # the one write: the lease of the watch made just now (oBIX 1.1 §12.4.5)
                        try:
                            self._call(s, secrets, urllib.parse.urljoin(wurl, lease.get("href") or "lease/"),
                                       f'<reltime val="PT{s["lease_s"]}S"/>'.encode(), method="PUT")
                        except ObixError as exc:  # not asked again: the station's lease is used
                            state["lease_refused"] = f"{str(exc)[:160]}; the station's own lease ({lease.get('val')}) is used"
                    w = {"url": wurl, "hrefs": []}
                missing = [h for h in by_href if h not in w["hrefs"]]
                if missing:
                    paths = [urllib.parse.urlsplit(h).path for h in missing]
                    body = '<obj is="obix:WatchIn"><list name="hrefs">' + "".join(f'<uri val="{p}"/>' for p in paths) + "</list></obj>"
                    res = [self._call(s, secrets, urllib.parse.urljoin(w["url"], "add/"), body.encode())]
                    w["hrefs"] += missing
                else:
                    res = []
                res.append(self._call(s, secrets, urllib.parse.urljoin(w["url"], "pollChanges/"), b"<obj/>"))
                break
            except ObixError as exc:
                expired = exc.bad_uri()
                gone = made or (w.get("url") if not expired else None)  # a watch Baler won't keep
                if gone:
                    self._drop_watch(s, secrets, gone)
                if attempt or not expired:
                    state["watch"] = {}
                    raise
                w = {}
        state["watch"] = w
        for out in res:
            vals = next((e for e in out if e.get("name") == "values"), None)
            for el in (list(vals) if vals is not None else []):
                it = by_href.get(self._same(s, urllib.parse.urljoin(s["url"], el.get("href") or "")))
                if it is None:
                    continue
                if _local(el.tag) == "err":
                    errors[it["point"]] = f"{it['address']}: {el.get('display') or el.get('is') or 'err'}"
                    continue
                unit = it["unit"] or ((el.get("unit") or "").rsplit("/", 1)[-1] or None)
                got.append((it["point"], _value(el), now, unit))
                meta_for[it["point"]] = (self._href(s, it["address"]), el)
        return got, errors

    def _read(self, s, secrets, items, wm: dict, state: dict | None = None) -> tuple[list, dict]:
        state = state if state is not None else {}
        now = time.time()
        got, errors, meta_for = [], {}, {}
        kinds = state.setdefault("kinds", {})
        watched = [it for it in items if s.get("watch") and kinds.get(it["point"]) == "value"]
        if watched:
            try:
                g, e = self._watch(s, secrets, state, watched, meta_for)
                got += g
                errors.update(e)
            except ObixError as exc:
                for it in watched:
                    errors[it["point"]] = f"watch: {str(exc)[:200]}"
        since = datetime.fromisoformat(s["since"]).replace(tzinfo=timezone.utc).timestamp() if s.get("since") else None
        for it in items:
            if it in watched:
                continue
            url = self._href(s, it["address"])
            try:
                obj = self._call(s, secrets, url)
                q = self._query_href(s, url, obj) if _local(obj.tag) not in VALUES else None
                if q is not None:
                    kinds[it["point"]] = "history"
                    meta_for[it["point"]] = (url, obj)
                    state.setdefault("query", {})[it["point"]] = {"href": q, "unit": it["unit"]}  # for the re-check
                    held = wm.get(it["point"], since - 0.001 if since else None)
                    if it["point"] in wm and s.get("overlap_s"):  # read again from before the newest held (late records)
                        held = max(held - s["overlap_s"], since - 0.001) if since else held - s["overlap_s"]
                    for ts, v in self._history(s, secrets, q, held):
                        got.append((it["point"], v, ts, it["unit"]))
                elif _local(obj.tag) in VALUES:
                    kinds[it["point"]] = "value"
                    meta_for[it["point"]] = (url, obj)
                    unit = it["unit"] or ((obj.get("unit") or "").rsplit("/", 1)[-1] or None)
                    got.append((it["point"], _value(obj), now, unit))
                else:
                    errors[it["point"]] = f"{it['address']} is a {_local(obj.tag)}, not a value or a history"
            except ObixError as exc:
                errors[it["point"]] = str(exc)[:200]
        done, meta, ranges = set(state.get("meta_done") or []), {}, {}
        for p, (url, el) in meta_for.items():
            if p not in done:
                meta[p] = self._meta(s, secrets, url, el, ranges)
                done.add(p)
        state["meta_done"] = sorted(done)
        if meta:
            state["meta"] = meta
        return got, errors

    def recheck(self, s, secrets, state: dict, held) -> tuple[list, dict]:
        """The daily re-check for late uploads: (readings of the days that grew, what was found).

        For each history (from where yesterday's stopped), one query over the last `recheck_days` whole
        UTC days, paged; its records counted per day against `held(point, start_ms, end_ms)`, the
        timestamps Baler holds. A day with more records on the station than here is written again (writes
        are idempotent by time); the others are not. At most RECHECK_REQUESTS queries and RECHECK_SECONDS
        (after the first history) a re-check; a history the bound cuts off is the first one next time."""
        days = int(s.get("recheck_days", 7) or 0)
        queries = state.get("query") or {}
        pts = sorted(queries)
        prev = state.get("recheck") or {}
        out = {"at": time.time(), "days": days, "histories": len(pts), "checked": 0, "requests": 0,
               "bound": RECHECK_REQUESTS, "reread": [], "notes": [], "cursor": 0}
        if not days or not pts:
            out["summary"] = fieldconn.recheck_text(out)
            return [], out
        today = datetime.now(timezone.utc).date()
        first = today - timedelta(days=days)
        if s.get("since"):
            first = max(first, datetime.fromisoformat(s["since"]).date())
        lo = datetime(first.year, first.month, first.day, tzinfo=timezone.utc).timestamp()
        hi = datetime(today.year, today.month, today.day, tzinfo=timezone.utc).timestamp()
        got: list = []
        start = int(prev.get("cursor") or 0) % len(pts)
        order = pts[start:] + pts[:start]
        t0 = time.monotonic()

        def stop(i: int) -> bool:  # the request bound, or the time budget once one history is done
            return out["requests"] >= RECHECK_REQUESTS or (i > 0 and time.monotonic() - t0 > RECHECK_SECONDS)
        for i, p in enumerate(order):
            recs: dict[float, object] = {}
            t, complete, cut, pages = lo, False, False, 1
            try:
                n = 0
                while n < pages:
                    if stop(i):  # this history again first next time, from here
                        cut = True
                        break
                    n += 1
                    flt = (f'<obj is="obix:HistoryFilter"><abstime name="start" val="{_abstime(t)}"/>'
                           f'<abstime name="end" val="{_abstime(hi - 0.001)}"/><int name="limit" val="{LIMIT}"/></obj>')
                    out["requests"] += 1
                    page = [r for r in _records(self._call(s, secrets, queries[p]["href"], flt.encode())) if lo <= r[0] < hi]
                    fresh = [r for r in page if r[0] not in recs]
                    recs.update(page)
                    if len(page) < LIMIT or not fresh:
                        complete = True
                        break
                    if n == 1:  # pages sized from the window and the interval the first page shows
                        step = (max(r[0] for r in page) - min(r[0] for r in page)) / (len(page) - 1) or 1.0
                        pages = min(RECHECK_MAX_PAGES, math.ceil((hi - lo) / step / (LIMIT - 1)) + 2)
                    t = max(r[0] for r in page)  # start is inclusive (§14.2.1): that record comes again, once
            except ObixError as exc:
                out["notes"].append(f"{p}: {str(exc)[:160]}")
                continue
            if cut:
                out["cursor"] = (start + i) % len(pts)
                why = f"at most {RECHECK_REQUESTS} queries" if out["requests"] >= RECHECK_REQUESTS else f"at most {RECHECK_SECONDS} s"
                out["notes"].append(f"{len(pts) - i} histories left for the next re-check ({why} a re-check)")
                break
            if not complete:  # counts of part of a range would say days shrank or grew that didn't
                out["notes"].append(f"{p}: more than {pages} queries' worth of records in {days} days; not re-checked")
                continue
            out["checked"] += 1
            station: dict[str, list] = {}
            for ts, v in recs.items():
                station.setdefault(datetime.fromtimestamp(ts, timezone.utc).date().isoformat(), []).append((ts, v))
            here: dict[str, int] = {}
            for ms in held(p, round(lo * 1000), round(hi * 1000)):
                day = datetime.fromtimestamp(ms / 1000, timezone.utc).date().isoformat()
                here[day] = here.get(day, 0) + 1
            for day, rows in sorted(station.items()):
                if len(rows) > here.get(day, 0):
                    out["reread"].append({"point": p, "day": day, "station": len(rows), "held": here.get(day, 0)})
                    got += [(p, v, ts, queries[p]["unit"]) for ts, v in rows]
        out["summary"] = fieldconn.recheck_text(out)
        return got, out

    def test(self, s, secrets) -> dict:
        errs: dict = {}
        items = self._items(s, secrets, {}, errs)
        got, errors = self._read(s, secrets, items[:10], {})
        errors.update(errs)
        sample = {}
        for p, v, _, _ in got:
            sample.setdefault(p, {"point": p, "value": v, "records": 0})["records"] += 1
        return {"detail": f"connected; {len(sample)} of {min(len(items), 10)} object(s) read"
                          + (f" ({len(items)} found)" if len(items) != len(s["items"]) else ""),
                "sample": list(sample.values()) + [{"point": p, "error": e} for p, e in errors.items()]}

    def poll(self, s, secrets, state) -> tuple[list, dict]:
        wm = dict(state.get("wm") or {})
        new = {k: v for k, v in state.items() if k != "meta"}
        errs: dict = {}
        items = self._items(s, secrets, new, errs)
        got, errors = self._read(s, secrets, items, wm, new)
        errors.update(errs)
        if errors and not got and len(errors) >= len(items):
            raise RuntimeError("nothing could be read: " + "; ".join(errors.values())[:400])
        for p, _, ts, _ in got:
            wm[p] = max(wm.get(p, ts), ts)
        new["wm"] = wm
        if errors:
            new["errors"] = errors
        return got, new

    def describe(self, s, secrets, addresses: dict[str, str]) -> dict[str, dict]:
        """{uri: tags} from each object's own attributes: name (navName), displayName (srcDescription),
        `is` (srcObject), unit (srcUnit, the obix:units name) and, for a bool or enum with a `range`, its
        state names (enum, from the range's display names)."""
        out = {}
        for uri, href in addresses.items():
            try:
                url = self._href(s, href)
                obj = self._call(s, secrets, url)
            except (ObixError, ValueError):
                continue
            tags = {"navName": obj.get("name"), "srcDescription": obj.get("displayName"),
                    "srcObject": obj.get("is") or _local(obj.tag),
                    "srcUnit": (obj.get("unit") or "").rsplit("/", 1)[-1] or None}
            if obj.get("range"):
                try:
                    rng = self._call(s, secrets, urllib.parse.urljoin(url, obj.get("range")))
                    names = [e.get("displayName") or e.get("display") or e.get("name") for e in rng]
                    if any(names):
                        tags["enum"] = ",".join(str(n or "") for n in names)
                except (ObixError, ValueError):
                    pass
            out[uri] = {k: v for k, v in tags.items() if v}
        return out

    def browse(self, s, secrets, at) -> list[dict]:
        url = self._href(s, at or "")
        root = self._call(s, secrets, url)
        out = []
        for el in root:
            if el.get("href") is None:
                continue
            row = {"address": urllib.parse.urljoin(url, el.get("href"))[len(s["url"]):] if
                   urllib.parse.urljoin(url, el.get("href")).startswith(s["url"]) else el.get("href"),
                   "name": el.get("name") or el.get("display") or el.get("href"), "kind": _local(el.tag),
                   "is": el.get("is")}
            if _local(el.tag) in VALUES:
                row["value"] = _value(el)
            out.append(row)
        return out


DRIVER = OBIX()
