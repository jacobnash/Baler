"""History from a file (#538): readings kept by a system being replaced, exported as CSV and loaded onto points that
are already here. Shown first: which columns or names matched a point, the period, the gaps, the time zone the times are
read in and what can't be read. A time the point already holds a reading for is left as it is, so loading a file twice
adds nothing and nothing stored is changed. Every load is kept with its file's name, and the point's page says so.

    GET   /history/loads            what was loaded from files, newest first; ?point= for one point
    POST  /history/loads            admin: {file, csv, site?, tz?, dates?, dry_run?}: preview, or load

Two shapes of file: a column of times and a column for each point (named in the first row), or the columns ts, point and
value. A point is named by its id, its name, or its equipment's name and its own."""

from __future__ import annotations

import csv
import io
import itertools
import math
import re
import statistics
import time
from datetime import datetime, timezone
from zoneinfo import ZoneInfo

from baler import haystack_api as ha
from baler.single import history, units

SCHEMA = """CREATE TABLE IF NOT EXISTS history_loads (
    id INTEGER PRIMARY KEY, ts REAL NOT NULL, who TEXT, file TEXT NOT NULL, point_uri TEXT NOT NULL, tz TEXT NOT NULL,
    rows INTEGER NOT NULL, from_ts REAL NOT NULL, to_ts REAL NOT NULL)"""
_SLASHED = re.compile(r"(\d{1,2})/(\d{1,2})/(\d{4})[ ,T]+(\d{1,2}):(\d{2})(?::(\d{2}))?\s*([AaPp][Mm])?")
_ZONE_NAMED = re.compile(r"(\S+(?:[+-]\d\d:\d\d|Z))\s+[A-Za-z][\w/+-]*")  # Haystack: an offset, then the zone's name
# commas only between groups of three; what follows is a unit, never more of the number ("72,5", "1 234", "1.234,5")
_NUMBER = re.compile(r"([+-]?(?:(?:[1-9]\d{0,2}(?:,\d{3})+|\d+)\.?\d*|\.\d+)(?:[eE][+-]?\d+)?)(?!\s*[\d.,])\s*(.*)")
_UNIT_AT_END = re.compile(r"\s*[(\[]([^()\[\]]+)[)\]]\s*$")
LIST_MAX = 500  # GET /history/loads: the newest this many
_ON, _OFF = ("true", "on", "active", "1"), ("false", "off", "inactive", "0")


def read_time(text: str, dates: str | None) -> datetime:
    """A time as written: with an offset, or naive (local). 3/4/2025 needs `dates`: "mdy" or "dmy"."""
    text = text.strip()
    m = _SLASHED.fullmatch(text)
    if m:
        if dates not in ("mdy", "dmy"):
            raise ValueError(f"{text}: say whether the month or the day comes first")
        a, b, year, hour, minute, sec = (int(x or 0) for x in m.groups()[:6])
        if m[7]:
            if not 1 <= hour <= 12:
                raise ValueError(f"{text}: not a time of day")
            hour = hour % 12 + (12 if m[7].lower() == "pm" else 0)
        return datetime(year, *((a, b) if dates == "mdy" else (b, a)), hour, minute, sec)
    named = _ZONE_NAMED.fullmatch(text)
    return datetime.fromisoformat(named[1] if named else text)


def to_ms(t: datetime, zone: ZoneInfo, seen) -> int:
    """Epoch ms. A local time in the hour the clocks repeat is the first of the two, and the second once the first is
    taken (`seen`); one in the hour they skip is refused."""
    if t.tzinfo is not None:
        return round(t.timestamp() * 1000)
    local = t.replace(tzinfo=zone)
    if local.astimezone(timezone.utc).astimezone(zone).replace(tzinfo=None) != t:
        raise ValueError(f"{t}: the clocks went forward over that time in {zone.key}")
    ms = round(local.timestamp() * 1000)
    return round(local.replace(fold=1).timestamp() * 1000) if ms in seen else ms


def read_value(text: str, rec: dict, unit: str | None):
    """The value as the point keeps it: its kind, in its unit. `unit`: the column's, for a number that names none."""
    kind, low = rec.get("kind") or "Number", text.lower()
    if kind == "Bool":
        if low in _ON or low in _OFF:
            return low in _ON
        raise ValueError(f"{text!r} is not on or off")
    if kind != "Number":
        return text
    m = _NUMBER.fullmatch(text)
    if not m or not math.isfinite(float(m[1].replace(",", ""))):
        raise ValueError(f"{text!r} is not a number" + (": a comma only separates thousands (1,234.5); write decimals with a point" if "," in text else ""))
    own, given = rec.get("unit"), m[2].strip() or unit
    x = float(m[1].replace(",", ""))
    return float(units.convert(x, given, own)) if given and own else x  # UnitError is a ValueError


def _points(app, scope, site: str | None) -> dict[str, list]:
    """What a file may call each point -> the points called that."""
    names: dict[str, list] = {}
    equips = {r["id"].id: str(r.get("dis") or "") for r in app.backend.read_filter("equip", None, scope)}
    for r in app.backend.read_filter("point", None, scope):
        uri = ha.ref_to_uri(r["id"].id)
        if uri.startswith(("urn:point:calc/", "urn:point:derived/")) or (site and getattr(r.get("siteRef"), "id", None) != site):
            continue  # a calc's or a script's history is worked out here
        dis, equip = str(r.get("dis") or ""), equips.get(getattr(r.get("equipRef"), "id", None), "")
        for name in {r["id"].id, uri, dis, f"{equip} {dis}".strip()} - {""}:
            names.setdefault(name.casefold(), []).append((uri, r, equip))
    return names


def _cells(text: str):
    """(row number, name, time, value) for each reading in the file, and the names in the order they come."""
    rows = csv.reader(io.StringIO(text.lstrip("\ufeff")))
    head = [c.strip() for c in next(rows, [])]
    low = [c.lower() for c in head]
    if {"point", "value"} <= set(low):
        ts = next((low.index(k) for k in ("ts", "time", "timestamp", "date") if k in low), None)
        if ts is None:
            raise ValueError("a file with the columns point and value needs one named ts")
        p, v = low.index("point"), low.index("value")
        for n, r in enumerate(rows, 2):
            if len(r) > max(ts, p, v):
                yield n, r[p].strip(), r[ts], r[v].strip()
        return
    if len(head) < 2:
        raise ValueError("the first row names the columns: the time, then one for each point (or ts, point, value)")
    for n, r in enumerate(rows, 2):
        for name, value in zip(head[1:], r[1:]):
            yield n, name, r[0], value.strip()


def plan(app, req: dict, scope) -> dict:
    """What a load would do: {"points": [...], "unmatched": [...], "problems": [...]}; each point's `samples` are its new
    readings, taken out before it is sent to anyone."""
    from baler.single import ranges

    text, dates = req.get("csv"), req.get("dates") or None
    if not isinstance(text, str) or not text.strip():
        raise ValueError("send the file's text as csv")
    try:
        zone = ZoneInfo(req["tz"]) if req.get("tz") else None
    except Exception:  # noqa: BLE001 - not found, or not a name at all
        raise ValueError(f"no time zone named {req['tz']!r} (like America/New_York)") from None
    names = _points(app, scope, str(req["site"]).lstrip("@") if req.get("site") else None)
    now, got, unmatched, problems, bad = time.time() * 1000, {}, {}, [], 0
    known: dict[str, dict | None] = {}
    for n, name, when, raw in _cells(text):
        if name not in known:
            unit = _UNIT_AT_END.search(name)
            hit = names.get(name.casefold()) or (names.get(name[:unit.start()].casefold()) if unit else None) or []
            if len(hit) == 1:
                uri, rec, equip = hit[0]
                known[name] = got.setdefault(uri, {"uri": uri, "name": name, "rec": rec, "equip": equip, "unit": unit and unit[1].strip(),
                                                   "zone": zone or ZoneInfo(ranges.record_zone(app, rec)), "all": {}, "repeated": 0})
            else:
                known[name] = None
                unmatched[name] = f"{len(hit)} points have this name: use the equipment's name and the point's, or its id" \
                    if hit else "no point has this name"
        pt = known[name]
        if pt is None or raw in ("", "NA", "N/A", "null"):
            continue
        try:
            ms = to_ms(read_time(when, dates), pt["zone"], pt["all"])
            if ms > now:
                raise ValueError(f"{when.strip()} is in the future")
            if ms < 0:  # #628: year 1 was loaded; no building's history is older than 1970
                raise ValueError(f"{when.strip()} is before 1970")
            value = read_value(raw, pt["rec"], pt["unit"])
        except ValueError as exc:
            bad += 1
            if len(problems) < 20:
                problems.append({"row": n, "point": name, "why": str(exc)})
            continue
        if ms in pt["all"]:
            pt["repeated"] += 1
        else:
            pt["all"][ms] = value
    out = []
    with app.pool.connection() as conn:
        for uri, pt in got.items():
            times = sorted(pt["all"])
            if not times:
                continue
            held = {int(t) for t in history.read_arrays(conn, uri, times[0], times[-1] + 1)[0]}
            steps = [b - a for a, b in itertools.pairwise(times)]
            usual = statistics.median(steps) if steps else 0
            gaps = [s for s in steps if s > 3 * usual]
            out.append({"id": "@" + ha.uri_to_ref(uri), "name": pt["name"], "dis": pt["rec"].get("dis"), "equip": pt["equip"],
                        "unit": pt["rec"].get("unit"), "unit_given": bool(pt["unit"]), "tz": pt["zone"].key, "readings": len(times),
                        "held": sum(1 for t in times if t in held), "repeated": pt["repeated"], "from": times[0] / 1000,
                        "to": times[-1] / 1000, "every_s": usual / 1000, "gaps": len(gaps), "longest_gap_s": max(gaps, default=0) / 1000,
                        "samples": [(uri, pt["all"][t], t, pt["rec"].get("unit")) for t in times if t not in held]})
    return {"points": out, "unmatched": [{"name": k, "why": v} for k, v in unmatched.items()], "problems": problems, "unreadable": bad}


def register(app) -> None:
    from baler.single import access
    from baler.single.app import json_body, require, send_json
    from baler.single.edit import _uri, _who

    with app.pool.connection() as conn:
        conn.execute(SCHEMA)

    @app.route("GET", "/history/loads")
    def get_loads(h, app, path, query, body):
        claims = require(h, app, "viewer")
        if not claims:
            return
        sc, point = access.scope(app, claims), _uri((query.get("point") or [None])[0])
        rows = []
        with app.pool.connection() as conn:  # #628: the newest 500 the caller may see, not the newest 500 then narrowed
            for r in conn.execute("SELECT ts, who, file, point_uri, tz, rows, from_ts, to_ts FROM history_loads "
                                  "WHERE point_uri = COALESCE(?, point_uri) ORDER BY id DESC", (point,)):
                if sc.allows(r[3]):
                    rows.append(r)
                    if len(rows) == LIST_MAX:
                        break
        import openhay as oh

        recs = dict(zip([r[3] for r in rows], app.backend.read_ids([oh.Ref(ha.uri_to_ref(r[3])) for r in rows]))) if rows else {}
        send_json(h, 200, [{"ts": r[0], "who": None if access.limited(sc) else r[1], "file": r[2], "point": "@" + ha.uri_to_ref(r[3]),
                            "dis": (recs.get(r[3]) or {}).get("dis"), "tz": r[4], "rows": r[5], "from": r[6], "to": r[7]} for r in rows])

    @app.route("POST", "/history/loads")
    def post_load(h, app, path, query, body):
        claims = require(h, app, "admin")
        if not claims:
            return
        req = json_body(h)
        try:
            if not isinstance(req, dict):
                raise TypeError("send a JSON object")
            name = str(req.get("file") or "").strip()[:200]
            if not name:
                raise ValueError("say which file this is (file): it is kept with what is loaded")
            out = plan(app, req, access.scope(app, claims))
        except (ValueError, TypeError, csv.Error) as exc:
            send_json(h, 400, {"error": str(exc)})
            return
        who, loaded = _who(app, claims), 0
        for pt in out["points"]:
            new = pt.pop("samples")
            pt["new"] = len(new)
            if req.get("dry_run", True) is not False or not new:
                continue
            row = (time.time(), who, name, new[0][0], pt["tz"], len(new), new[0][2] / 1000, new[-1][2] / 1000)
            with app.pool.connection() as conn, history.own(who):  # a point at a time, so live readings aren't kept waiting; a load cut
                # short is finished by loading the file again
                history.write_point_values(conn, new, then=lambda c, row=row: c.execute(
                    "INSERT INTO history_loads (ts, who, file, point_uri, tz, rows, from_ts, to_ts) VALUES (?,?,?,?,?,?,?,?)", row))
            loaded += len(new)
        send_json(h, 200, {**out, "loaded": loaded})
