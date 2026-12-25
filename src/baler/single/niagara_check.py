"""A read-only check of a Niagara station's open routes, for a station owner to run and send back.

    python -m baler.single niagara-check --url https://station.example --user reader [--out FILE]
        [--keep-names] [--pin SHA256] [--obix-path /obix/] [--haystack-path /haystack]

The password is asked for at the prompt (getpass) and taken from nowhere else: not the command line,
not the environment, not a file. Needs only this package (standard library), no data directory.

What it does, in order, within a time limit (110 s) and a cap on requests (200, at most 4 a second):
oBIX, then nhaystack. For each: whether sign-in worked and how, the versions the station reports, how
many points and histories it can see, ten points with names and units, one day of history for three
of them, a watch opened with a short lease and closed again, and anything it didn't understand.

It makes no writes of any kind. The client refuses, before sending, any request that isn't a read
(baler.single.niagara.Guard): no pointWrite, invokeAction, hisWrite or nhaystack `extended` op, by any
method; no oBIX PUT or DELETE, and POST only to history queries and to the watch it opened itself.

The report is plain text. Unless --keep-names: the station's address, the user name, the station name,
point names, ids and slot paths, and values are replaced by placeholders. Every unexpected response is
kept in full with credentials, session tokens and cookies stripped (and the same placeholders). It
records a lot about the protocol and as little as it can about the building.

Nothing here has been run against a real station: it is tested against stand-ins built from public
sources (tests/niagara_standins.py), see todo/niagara-notes.md.

HTTPS: the station's certificate is verified. A station with a self-signed certificate is refused before
anything is sent, and the report shows the certificate's SHA-256 fingerprint; once the owner has
confirmed it, run again with --pin <that fingerprint>. Then only that exact certificate is accepted.
There is no option to turn checking off.
"""

from __future__ import annotations

import argparse
import base64
import getpass
import itertools
import json
import re
import statistics
import sys
import time
import urllib.parse
import xml.etree.ElementTree as ET
from datetime import datetime, timezone

from baler.single import niagara as N

TIME_LIMIT = 110.0
MAX_REQUESTS = 200
RATE = 4.0  # requests a second, at most
SAMPLE = 10
HISTORIES = 3
WATCH_LEASE_S = 30

# Words that are Niagara's or Haystack's, not the building's: never replaced by a placeholder.
PROTOCOL_WORDS = {
    "Drivers", "points", "Points", "histories", "Histories", "config", "Services", "Config", "Station", "station",
    "point", "his", "cur", "equip", "site", "kind", "unit", "tz", "dis", "id", "navName", "Number", "Bool", "Str",
    "true", "false", "null", "obix", "haystack", "about", "ops", "read", "nav", "hisRead", "watchSub", "watchPoll",
    "watchUnsub", "lease", "query", "data", "value", "timestamp", "AuditHistory", "LogHistory", "slot", "sep",
    "ComponentSpace", "HistorySpace", "Site", "Folder", "baja", "control", "formats", "watchService", "make", "add",
    "remove", "pollChanges", "pollRefresh", "delete", "batch", "ranges", "Lobby", "lobby", "History", "history"}

# Project Haystack's own tag names (the common ones): shown in the report by name. Any other tag name
# is the station's own and may name the building, so it is counted, not shown, unless --keep-names.
HAYSTACK_TAGS = frozenset({
    "ahu", "air", "airHandlingEquip", "ac", "boiler", "chilled", "chiller", "cmd", "co2", "cold", "condenser",
    "cool", "coil", "current", "damper", "delta", "demand", "device", "discharge", "effective", "elec",
    "electric", "elecMeter", "energy", "enable", "entering", "equip", "equipRef", "exhaust", "fan", "flow",
    "floor", "freq", "geoAddr", "geoCity", "geoCoord", "geoCountry", "geoState", "heat", "heating", "hot",
    "humidity", "hvac", "leaving", "load", "meter", "mixed", "mode", "motor", "occ", "occupied", "outside",
    "phase", "power", "pressure", "primaryFunction", "pump", "return", "room", "run", "sensor", "setpoint",
    "site", "siteRef", "sp", "speed", "stage", "static", "status", "supply", "temp", "unocc", "valve", "vav",
    "volt", "water", "weather", "zone"})

# keys of an unexpected JSON answer whose values (or refs) name the building, and those that don't
_NAME_KEYS = frozenset({"id", "dis", "navName", "navId", "n4SlotPath", "axSlotPath", "n4HistoryId", "axHistoryId",
                        "axHistoryRef", "axPointRef", "siteRef", "equipRef", "stationName", "serverName", "name", "href"})
_PLAIN_KEYS = frozenset({"kind", "unit", "tz", "axType", "curStatus", "axStatus", "hisInterpolate", "enum", "ver",
                         "productName", "productVersion", "moduleName", "moduleVersion", "haystackVersion", "mime",
                         "err", "errTrace", "summary", "levelDis", "curVal", "val", "writeVal"})  # values: blanked, not learned


class Redactor:
    """Replaces what identifies the building with numbered placeholders, consistently, in any text."""

    def __init__(self, keep: bool):
        self.keep = keep
        self.map: dict[str, str] = {}
        self.n: dict[str, int] = {}
        self.secrets: list[str] = []

    def secret(self, s: str) -> None:
        if s:
            self.secrets.append(s)

    def add(self, real, kind: str) -> str:
        real = str(real or "")
        if self.keep or len(real) < 3 or real in PROTOCOL_WORDS or real.endswith("Network") or real.startswith("<"):
            return real
        if real not in self.map:
            self.n[kind] = self.n.get(kind, 0) + 1
            self.map[real] = f"<{kind}-{self.n[kind]}>"
        return self.map[real]

    def path(self, path: str, kind: str = "name") -> str:
        """Each part of a slot path, id or href, so a device's name is hidden wherever it appears."""
        for part in re.split(r"[./:|]+", path or ""):
            plain_ = urllib.parse.unquote(part.replace("$", "%")) if "$" in part else part
            # the same name as a slot path writes it ($20), as an nhaystack id does (-, ~) and plainly
            for p in {part, plain_, part.replace("$20", "-").replace("$", "~"), plain_.replace(" ", "-")}:
                if p and not p.replace("-", "").isdigit():
                    self.add(p, kind)
        return self(path)

    def __call__(self, text) -> str:
        text = str(text)
        for s in self.secrets:
            text = text.replace(s, "<stripped>")
        for real in sorted(self.map, key=len, reverse=True):
            text = text.replace(real, self.map[real])
        return text

    def value(self, v) -> str:
        if self.keep:
            return json.dumps(N.plain(v), default=str)
        if v is None:
            return "null"
        return "<number value>" if isinstance(v, N.Num) else f"<{type(N.plain(v)).__name__} value>"

    def url(self, url: str, keep_segments=()) -> None:
        """Learn every name in a logged URL: each path segment (escaped and not) and the id/navId parameters, so
        a path the walk reached but didn't finish still shows no name."""
        u = urllib.parse.urlsplit(url)
        for seg in u.path.split("/"):
            if seg and seg not in keep_segments:
                self.path(seg)
                self.path(urllib.parse.unquote(seg))
        for k, v in urllib.parse.parse_qsl(u.query):
            if k in ("id", "navId"):
                self.path(v.lstrip("@"), "id")

    def learn_body(self, text: str) -> None:
        """Learn the names in an unexpected answer (JSON grid or oBIX XML) before it is printed whole."""
        if self.keep or not text:
            return
        try:
            data = json.loads(text)
        except ValueError:
            data = None
        if data is not None:
            self._learn_json(data, None)
            return
        try:
            root = ET.fromstring(text)
        except ET.ParseError:
            return
        for el in root.iter():
            if el.get("href"):
                self.path(urllib.parse.unquote(el.get("href")))
            for a in ("name", "displayName", "display"):
                if el.get(a):
                    self.add(el.get(a), "name")
            if el.tag.rsplit("}", 1)[-1] in ("str", "uri") and el.get("val"):
                self.path(el.get("val"))

    def _learn_json(self, v, key) -> None:
        if isinstance(v, dict):
            for k, x in v.items():
                if k != "meta":  # an error grid's message stays readable
                    self._learn_json(x, k)
        elif isinstance(v, list):
            for x in v:
                self._learn_json(x, key)
        elif isinstance(v, str) and key not in _PLAIN_KEYS:
            if v[1:2] == ":" and v[0] in "ntdhmbcu-z":  # numbers, times, markers: not names
                return
            if v.startswith("r:"):
                rid, _, dis = v[2:].partition(" ")
                self.path(rid, "id")
                self.add(dis, "name")
            else:
                text = v.removeprefix("s:")
                self.path(text) if key in _NAME_KEYS else self.add(text, "name")

    def body(self, text: str) -> str:
        """An unexpected response: values blanked (unless kept), names replaced, secrets stripped."""
        if not self.keep:
            text = re.sub(r'("(?:curVal|val|writeVal)"\s*:\s*)("(?:[^"\\]|\\.)*"|[-0-9.eE]+|true|false)', r'\1"<value>"', text)
            text = re.sub(r'(<(?:real|bool|enum|int)\b[^>]*?\sval=")[^"]*"', r'\1<value>"', text)
        return self(text)


def _spacing(ts: list[float]) -> str:
    if len(ts) < 2:
        return "too few records to tell"
    d = [b - a for a, b in itertools.pairwise(ts)]
    med = statistics.median(d)
    regular = sum(1 for x in d if abs(x - med) <= 1) / len(d)
    shape = "regular (interval)" if regular > 0.9 else "irregular (change of value, or gaps)"
    return f"median {med:.0f} s between records; {regular:.0%} at that spacing: {shape}"


def _tz_shape(tz) -> str:
    if not tz:
        return "no tz tag (hisRead needs one, haystack-java HServer.java:302-306)"
    tz = str(tz)
    if tz.startswith(("GMT", "Etc")) or re.match(r"^[+-]\d", tz):
        return f"offset form ({tz}): not an Olson zone"
    return "city form (an Olson zone)"


PIN_HOW = "If the station's owner confirms this fingerprint, run the check again with --pin <the fingerprint>."


def _not_understood(http: N.Http, exc: Exception) -> str:
    """An answer this client didn't expect: the exchange it came from is kept whole in the report."""
    why = f"{type(exc).__name__}: {exc}"[:300]
    http.mark_unexpected(f"not understood ({why})")
    return f"Not understood, so this section stopped here: {why} (the exchange is under Unexpected responses)"


class Check:
    def __init__(self, url: str, user: str, password: str, keep: bool = False, tls_pin: str | None = None,
                 time_limit: float = TIME_LIMIT, max_requests: int = MAX_REQUESTS, rate: float = RATE,
                 obix_path: str = "/obix/", haystack_path: str = "/haystack"):
        p = urllib.parse.urlsplit(url)
        if p.scheme not in ("http", "https") or not p.hostname:
            raise ValueError("--url is the station's address, http(s)://host[:port]")
        self.root = f"{p.scheme}://{p.netloc}"
        self.user, self.password = user, password
        self.tls_pin = N.tlspin.normalize(tls_pin) if tls_pin else None
        self.started = time.monotonic()
        self.guard = N.Guard(read_only=True, watches=True, max_requests=max_requests, min_gap=1.0 / rate,
                             deadline=self.started + time_limit)
        self.limits = {"time_limit_s": time_limit, "max_requests": max_requests, "rate_per_s": rate}
        self.red = Redactor(keep)
        self.red.secret(password)
        self.red.secret(base64.b64encode(f"{user}:{password}".encode()).decode())  # a Basic header, wherever it shows
        self.red.add(p.netloc, "station-address")
        self.red.add(p.hostname, "station-address")
        self.red.add(user, "user")
        self.obix_url = self.root + "/" + obix_path.strip("/") + "/"
        self.hay_url = self.root + "/" + haystack_path.strip("/")
        self.sections: list[tuple[str, list[str]]] = []
        self.https: list[N.Http] = []
        self.stopped: str | None = None

    def http(self, base: str) -> N.Http:
        h = N.Http(base, self.guard, tls_pin=self.tls_pin, tls_how=PIN_HOW)
        self.https.append(h)
        return h

    # ------------------------------------------------------------------ oBIX
    def obix(self) -> list[str]:
        out, r = [], self.red
        c = N.Obix(self.obix_url, self.user, self.password, self.http(self.obix_url))
        try:
            st, h, _ = c.http.send("GET", self.obix_url, headers={"Accept": "text/xml"}, auth="")
            out.append(f"Without credentials the lobby answers HTTP {st}"
                       + (f", challenge: {N.strip_auth('WWW-Authenticate', N._hdr(h, 'WWW-Authenticate'))}" if st == 401 else ""))
            try:
                lobby = c.lobby()
            except N.ServerError as exc:
                out.append(f"Sign-in: did not work ({exc}). Tried HTTP Basic, the only scheme oBIX's REST binding names (RFC 2617).")
                return out
            out.append("Sign-in: worked, HTTP Basic")
            out.append("Lobby children: " + ", ".join(sorted(k for k in lobby if k)))
            if "about" in lobby:
                ab = c.about(lobby["about"])
                if ab.get("serverName"):
                    r.add(ab["serverName"], "station-name")
                out.append("About: " + "; ".join(f"{k}={ab[k]}" for k in ab))
            pts, notes = [], []
            if "config" in lobby:
                pts = c.walk(lobby["config"], max_requests=40, max_points=2000, notes=notes)
            hist = []
            if "histories" in lobby:
                for surl, _ in c.children(lobby["histories"])[:3]:
                    hist += [u for u, el in c.children(surl)]
            for p in pts:
                r.path(p["href"])
                if p.get("displayName"):
                    r.add(p["displayName"], "name")
                if p.get("display"):
                    r.add(p["display"], "display")
            for u in hist:
                r.path(u[len(self.obix_url):])
            out.append(f"Points seen under config: {len(pts)}" + (" (at least; " + "; ".join(notes) + ")" if notes else ""))
            out.append(f"Histories seen: {len(hist)} (first {min(3, len(hist))} station folders only)" if hist else "Histories seen: 0")
            facets = sorted({k for p in pts for k in p if k in N.FACETS})
            out.append("Facets the station puts on points: " + (", ".join(facets) or "none"))
            out.append("Sample points (name | kind | unit | value | facets):")
            for p in sorted(pts, key=lambda x: x["href"])[:SAMPLE]:
                out.append(f"  {r(p['href'])} | {p['kind']} | {p.get('unit') or '-'} | {r.value(p.get('value'))} | "
                           + ", ".join(f"{k}" for k in p if k in N.FACETS))
            out.append("One day of history:")
            for u in hist[:HISTORIES]:
                try:
                    q = c.query_href(u)
                    if q is None:
                        out.append(f"  {r(u)}: no query op")
                        continue
                    recs = c.history(q, time.time() - 86400, time.time(), limit=500)
                except (N.ServerError, N.Refused) as exc:  # Refused: its query op isn't an obix:History's
                    out.append(f"  {r(u[len(self.obix_url):])}: {r(exc)}")
                    continue
                ts = [t for t, _ in recs]
                out.append(f"  {r(u[len(self.obix_url):])}: {len(recs)} records; {_spacing(ts)}; value kinds "
                           f"{sorted({type(v).__name__ for _, v in recs})}")
            out.append(self.obix_watch(c, lobby, pts))
        except (N.Limit, N.Refused) as exc:
            self.stopped = self.stopped or str(exc)
            out.append(f"Stopped: {exc}")
        except N.Redirected as exc:
            out.append(f"Not reached: {exc}")
        except N.ServerError as exc:
            out.append(f"Error: {exc}")
        except N.tlspin.CertRefused:  # not an answer: nothing was sent (Check.run says so, with the fingerprint)
            raise
        except Exception as exc:  # noqa: BLE001 - an answer this client didn't expect: reported, never a crash without a report
            out.append(_not_understood(c.http, exc))
        finally:
            failed = c.close_all()
            if failed:
                out.append("Watch NOT closed: " + "; ".join(failed))
        if c.unknown:
            out.append("Not understood: " + "; ".join(c.unknown[:20]))
        return out

    def obix_watch(self, c: N.Obix, lobby: dict, pts: list[dict]) -> str:
        if "watchService" not in lobby:
            return "Watch: no watchService in the lobby"
        hrefs = ["/" + "/".join(self.obix_url.split("/")[3:]) + p["href"] for p in pts if "history" not in p][:3]
        if not hrefs:
            return "Watch: no points to watch"
        w, _, lease = c.watch_make(lobby["watchService"])
        got = c.watch_add(w, hrefs)
        again = c.watch_poll(w, refresh=True)
        c.watch_delete(w)
        return (f"Watch: made (the station's lease {lease}; not shortened, that would be a write), added {len(hrefs)} "
                f"points ({len(got)} values back), pollRefresh gave {len(again)}, deleted")

    # ------------------------------------------------------------------ nhaystack
    def haystack(self) -> list[str]:
        out, r = [], self.red
        c = N.NHaystack(self.hay_url, self.user, self.password, self.http(self.hay_url))
        try:
            try:
                method = c.login()
            except N.AuthFailed as exc:
                out.append(f"Sign-in: did not work ({exc})")
                return out
            except N.ServerError as exc:
                out.append(f"Not reachable: {exc}")
                return out
            out.append(f"Sign-in: worked, {method}")
            ab = c.about()
            if ab.get("serverName"):
                r.add(ab["serverName"], "station-name")
            out.append("About: " + "; ".join(f"{k}={N.plain(v)}" for k, v in ab.items()))
            ops = c.ops()
            reads = [o for o in ops if o in N.HAYSTACK_READS | N.HAYSTACK_WATCH]
            out.append(f"Ops offered: {', '.join(ops)}")
            out.append(f"  of which this check may use: {', '.join(reads)}; the rest change the station and are refused")
            notes: list[str] = []
            recs = N.discover(c, max_nav=25, notes=notes)
            for rid, rec in recs.items():
                r.path(rid, "id")
                for k in ("dis", "navName", "n4SlotPath", "axSlotPath", "n4HistoryId", "axHistoryId"):
                    if isinstance(rec.get(k), str):
                        r.path(rec[k]) if "/" in rec[k] else r.add(rec[k], "name")
                for k in ("siteRef", "equipRef", "axHistoryRef", "axPointRef"):
                    if isinstance(rec.get(k), N.Ref):
                        r.path(rec[k].id, "id")
            his = [k for k, v in recs.items() if "his" in v]
            forms: dict[str, int] = {}
            for k in recs:
                forms[k.split(".", 1)[0] + "."] = forms.get(k.split(".", 1)[0] + ".", 0) + 1
            out.append(f"Points seen: {len(recs)} (read and nav together); with history: {len(his)}")
            if notes:
                out.append("  " + "; ".join(notes))
            out.append("Id forms: " + ", ".join(f"{k} {v}" for k, v in sorted(forms.items()))
                       + " (C. component slot path, H. history, S. site-equip-point, c./h. old base64: nhaystack readme §6)")
            tagsets = {}
            for v in recs.values():
                for t in v:
                    tagsets[t] = tagsets.get(t, 0) + 1
            known = {t: n for t, n in tagsets.items() if r.keep or t in N.NHAYSTACK_AUTO_TAGS or t in HAYSTACK_TAGS}
            other = len(tagsets) - len(known)
            out.append("Tags and how many points carry them: " + ", ".join(f"{t} {n}" for t, n in sorted(known.items()))
                       + (f"; and {other} other tag names, the station's own (names hidden; --keep-names shows them)" if other else ""))
            own = [k for k, v in recs.items() if set(v) - N.NHAYSTACK_AUTO_TAGS - {"siteRef", "equipRef"}]
            out.append(f"Points with tags beyond nhaystack's own: {len(own)} of {len(recs)}")
            out.append("Sample points (id | kind | unit | tz | curVal | his | hisInterpolate):")
            for k in sorted(recs)[:SAMPLE]:
                v = recs[k]
                out.append(f"  {r(k)} | {v.get('kind')} | {v.get('unit') or '-'} | {_tz_shape(v.get('tz')) if 'his' in v else '-'} | "
                           f"{r.value(v.get('curVal'))} | {'his' if 'his' in v else '-'} | {v.get('hisInterpolate') or '-'}")
            out.append("One day of history (range \"yesterday\", read in the point's own tz):")
            for k in sorted(his)[:HISTORIES]:
                try:
                    rows = c.his_read(k, "yesterday")
                    out.append(f"  {r(k)}: {len(rows)} records; {_spacing([t for t, _ in rows])}; value kinds "
                               f"{sorted({type(x).__name__ for _, x in rows})}; tz {_tz_shape(recs[k].get('tz'))}")
                except (N.ServerError, ValueError, KeyError, TypeError) as exc:
                    out.append(f"  {r(k)}: {r(exc)}")
            cur = [k for k, v in recs.items() if "cur" in v][:3]
            if cur and "watchSub" in ops:
                wid, rows, lease = c.watch_open(cur, WATCH_LEASE_S, dis="baler niagara-check")
                polled = c.watch_poll(wid, refresh=True)
                c.watch_close(wid)
                out.append(f"Watch: opened with a {WATCH_LEASE_S} s lease (station says {N.plain(lease)}), "
                           f"{len(rows)} values, refresh gave {len(polled)}, closed")
        except (N.Limit, N.Refused) as exc:
            self.stopped = self.stopped or str(exc)
            out.append(f"Stopped: {exc}")
        except N.ServerError as exc:
            out.append(f"Error: {r(exc)}")
        except N.tlspin.CertRefused:  # not an answer: nothing was sent (Check.run says so, with the fingerprint)
            raise
        except Exception as exc:  # noqa: BLE001 - an answer this client didn't expect: reported, never a crash without a report
            out.append(_not_understood(c.http, exc))
        finally:
            failed = c.close_all()
            if failed:
                out.append("Watch NOT closed: " + "; ".join(failed))
            for x in c.secrets:  # the session token and the SCRAM proof, wherever they might show
                r.secret(x)
        if c.unknown:
            out.append("Values not understood: " + "; ".join(sorted(set(c.unknown))[:20]))
        return out

    # ------------------------------------------------------------------ the whole run
    def run(self) -> str:
        for name, fn in (("oBIX at " + self.obix_url, self.obix), ("nhaystack at " + self.hay_url, self.haystack)):
            if self.stopped:
                self.sections.append((name, [f"Not tried: {self.stopped}"]))
                continue
            try:
                self.sections.append((name, fn()))
            except N.tlspin.CertRefused as exc:  # nothing was sent: the other route is the same station
                self.stopped = f"the station's certificate was refused: {exc}"
                self.sections.append((name, [f"Certificate refused: {exc}"]))
            except Exception as exc:  # noqa: BLE001 - belt and braces: a report is always written
                self.sections.append((name, [f"Not understood: {type(exc).__name__}: {exc}"[:300]]))
        return self.report()

    def report(self) -> str:
        r = self.red
        secs = time.monotonic() - self.started
        log = [e for h in self.https for e in h.tidy_log()]
        keep_segments = {p for u in (self.obix_url, self.hay_url) for p in urllib.parse.urlsplit(u).path.split("/")}
        for e in log:
            r.url(e["url"], keep_segments)
            if e.get("unexpected") or e.get("error"):
                r.learn_body(e.get("response_body") or "")
        used: dict[str, int] = {}
        for e in log:  # GETs counted together; each POST by the op it went to
            op = urllib.parse.urlsplit(e["url"]).path.rstrip("/").rsplit("/", 1)[-1]
            key = e["method"] if e["method"] == "GET" and not e["url"].startswith(self.hay_url) else f"{e['method']} {op}"
            used[key] = used.get(key, 0) + 1
        lines = [
            "Baler Niagara check: report",
            "=" * 27,
            (f"Made: {datetime.now(timezone.utc).strftime('%Y-%m-%d %H:%M UTC')}; took {secs:.0f} s; {self.guard.sent} requests "
             f"(limits: {self.limits['max_requests']} requests, {self.limits['rate_per_s']:g} a second, {self.limits['time_limit_s']:g} s)"),
            f"Station: {r(self.root)}   User: {r(self.user)}",
            "Names, addresses and values: " + ("KEPT (--keep-names)" if r.keep else
                                              "replaced by placeholders like <name-1>; run with --keep-names to keep them"),
            "Writes: none. Every request this run sent was a read; requests by method and op: "
            + ", ".join(f"{k} x{v}" for k, v in sorted(used.items())),
        ]
        if self.guard.refused:
            lines.append("Refused by this client before sending: " + "; ".join(self.guard.refused))
        if self.stopped:
            lines.append(f"Stopped early: {self.stopped}")
        lines.append("Tested only against stand-ins built from public sources; this may be the first real station it meets.")
        for name, body in self.sections:
            lines += ["", f"== {name}", *body]
        bad = [e for e in log if e.get("unexpected") or e.get("error")]
        lines += ["", f"== Unexpected responses ({len(bad)}), in full: credentials, session tokens and cookies stripped"]
        for i, e in enumerate(bad, 1):
            lines += [f"--- {i}. {e['method']} {e['url']} -> {e.get('status', e.get('error'))} ({e.get('unexpected') or 'no answer'})",
                      "request headers: " + json.dumps(e.get("request_headers"), ensure_ascii=False),
                      "response headers: " + json.dumps(e.get("response_headers"), ensure_ascii=False),
                      "response body:", r.body(e.get("response_body") or "")]
        lines += ["", "== Every request: method, path, status, milliseconds, bytes"]
        for e in log:
            lines.append(f"{e['method']} {urllib.parse.urlsplit(e['url']).path}{'?' if urllib.parse.urlsplit(e['url']).query else ''}"
                         f" {e.get('status', e.get('error'))} {e.get('ms', '-')} {e.get('bytes', '-')}")
        return "\n".join(r(x) if not x.startswith("response body") else x for x in lines) + "\n"


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(prog="python -m baler.single niagara-check",
                                 description="A read-only check of a Niagara station's oBIX and nhaystack routes. "
                                             "The password is asked for; it is never taken from arguments, the "
                                             "environment or a file.")
    ap.add_argument("--url", required=True, help="the station, e.g. https://station.example or http://10.0.0.5:8080")
    ap.add_argument("--user", required=True, help="a read-only account is enough")
    ap.add_argument("--out", default="niagara-check-report.txt", help="the report to write (plain text)")
    ap.add_argument("--keep-names", action="store_true", help="keep the address, user, point names and values in the report")
    ap.add_argument("--pin", metavar="SHA256", help="accept the station's own (self-signed) certificate with this SHA-256 "
                    "fingerprint, and only that one: a refused certificate's fingerprint is shown in the report")
    ap.add_argument("--obix-path", default="/obix/")
    ap.add_argument("--haystack-path", default="/haystack")
    args = ap.parse_args(argv)
    password = getpass.getpass(f"Password for {args.user}: ")
    try:
        chk = Check(args.url, args.user, password, keep=args.keep_names, tls_pin=args.pin,
                    obix_path=args.obix_path, haystack_path=args.haystack_path)
    except ValueError as exc:
        ap.error(str(exc))
    text = chk.run()
    with open(args.out, "w", encoding="utf-8") as f:
        f.write(text)
    head = text.split("\n== Unexpected", 1)[0]
    print(head)
    print(f"The report is in {args.out}. Read it before sending it back.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
