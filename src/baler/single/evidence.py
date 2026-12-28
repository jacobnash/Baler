"""
One point's record against its limits (#411): a room's humidity over twelve months, every time it went outside its
limits, what was done about it, on screen and as a page to print and sign.

A point's limits are tags on it: `limitLow` and `limitHigh` (a number in the point's unit, or one with its own unit),
and `limitSource`, where they come from. They are what the reader is asked to show, so they are declared, never
assumed: minVal and maxVal are what a point can read or be commanded to, and aren't used here.

    GET  /evidence?point=&range=         the limits, how much of the range has readings, every excursion (when it began
                            and ended, how far, its notes) and a line a month
    GET  /evidence/report?point=&range=  the same as a page to print
    POST /evidence/notes {point, at, cause, action}      why an excursion happened and what was done. Operators and
                            admins; kept with who and when, never changed or deleted

A reading holds until the next one, but no longer than validity's allowance: past that there is no reading, so an
excursion ends there as "no readings" and the time isn't counted as within the limits. An excursion already under way
when the range begins is read back to its start, up to LOOK_BACK_DAYS.
"""

from __future__ import annotations

import html
import time
from datetime import datetime, timedelta
from itertools import pairwise
from zoneinfo import ZoneInfo

import numpy as np

from baler import haystack_api as ha
from baler.single import access, ranges

LOOK_BACK_DAYS = 31  # ponytail: an excursion longer than this before the range starts is shown from here
MAX_LISTED = 500
MAX_TEXT = 2000
CHART_BUCKETS = 300


def limits(rec: dict) -> dict:
    """{"low", "high" (in the point's unit, or None), "source"} from a point's tags. ValueError for one that can't be read."""
    from baler.single import units

    out = {"low": None, "high": None, "source": str(rec.get("limitSource") or "") or None}
    for side in ("low", "high"):
        v = rec.get(f"limit{side.title()}")
        if v is None:
            continue
        n, u = getattr(v, "val", v), getattr(v, "unit", None)
        if isinstance(n, bool) or not isinstance(n, (int, float)):
            raise ValueError(f"limit{side.title()} isn't a number: {n}")  # noqa: TRY004 - a 400, as every bad input is
        out[side] = float(units.convert(n, u, rec.get("unit"))) if u else float(n)
    if out["low"] is not None and out["high"] is not None and out["low"] >= out["high"]:
        raise ValueError(f"the low limit ({out['low']:g}) isn't under the high one ({out['high']:g})")
    return out


def _hold(ts: np.ndarray, rec: dict) -> float:
    """How long (ms) a reading stands with none after it: validity's rule over the range's own readings."""
    from baler.single import validity

    cov = "cov" in rec or "cov" in (str(rec.get("hisMode")).lower(), str(rec.get("hisInterpolate")).lower())
    return 1000 * (validity.cov_allowance() if cov else validity.allowance(ts / 1000, ts[-1] / 1000) if len(ts) else 0)


def _months(first: str, last: str, z: ZoneInfo):
    """(month, start ms, end ms) of each calendar month from one date to another, on the site's clock."""
    d, end = datetime.fromisoformat(first), datetime.fromisoformat(last) + timedelta(days=1)
    while d < end:
        nxt = min((d.replace(day=1) + timedelta(days=32)).replace(day=1), end)
        yield d.strftime("%Y-%m"), d.replace(tzinfo=z).timestamp() * 1000, nxt.replace(tzinfo=z).timestamp() * 1000
        d = nxt


def record(app, rec: dict, rng: str) -> dict:
    """The point's record over a range: see the module."""
    from baler.single import exports, history

    if rec.get("kind") not in (None, "Number"):
        raise ValueError("limits are for a point that reads a number")
    lim = limits(rec)
    uri, zone, z_ref = access.to_uri(rec["id"].id), ranges.record_zone(app, rec), exports._ref(rec.get("siteRef"))
    z = ZoneInfo(zone)
    span = ranges.resolve(app, rng, [z_ref] if z_ref else None)
    a, b = span["start"] * 1000, span["end"] * 1000
    dis = exports.names(app)
    out = {"point": rec["id"].id, "dis": str(rec.get("dis") or rec["id"].id), "site": z_ref, "site_dis": dis.get(z_ref, ""),
           "equip_dis": dis.get(exports._ref(rec.get("equipRef")), ""), "unit": rec.get("unit") or "", "tz": zone,
           "resolved": ranges.public(span), "limits": lim, "caution": exports._note(rec) or None}
    with app.pool.connection() as conn:
        ts, vals = history.read_arrays(conn, uri, int(a - LOOK_BACK_DAYS * 86_400_000), int(b))
        notes = [{"at_ms": t, "cause": c, "action": x, "who": w, "noted_at": ranges.iso(n, zone)} for t, c, x, w, n in conn.execute(
            "SELECT at_ms, cause, action, who, noted_at FROM excursion_notes WHERE point_uri = ? AND at_ms < ? ORDER BY noted_at, id", (uri, int(b)))]
    vals = np.asarray(vals, float)
    keep = np.isfinite(vals)
    ts, vals = np.asarray(ts, float)[keep], vals[keep]
    end = np.minimum(np.append(ts[1:], b), ts + _hold(ts, rec))  # each reading stands until here
    side = np.zeros(len(ts), int)
    if lim["low"] is not None:
        side[vals < lim["low"]] = -1
    if lim["high"] is not None:
        side[vals > lim["high"]] = 1

    def held(mask, x, y):
        return float(np.clip(np.minimum(end[mask], y) - np.maximum(ts[mask], x), 0, None).sum())

    everything, outside = np.ones(len(ts), bool), side != 0
    inside_range = (ts >= a) & (ts < b)
    out["readings"] = int(inside_range.sum())
    out["covered_pct"] = round(100 * held(everything, a, b) / (b - a), 1) if b > a else None
    out["hours_out"] = round(held(outside, a, b) / 3_600_000, 1)
    out["months"] = []
    for name, x, y in _months(span["first"], span["last"], z):
        here = (ts >= x) & (ts < y)
        if x < b:
            out["months"].append({"month": name, "readings": int(here.sum()), "lowest": float(vals[here].min()) if here.any() else None,
                                  "highest": float(vals[here].max()) if here.any() else None, "hours_out": round(held(outside, x, min(y, b)) / 3_600_000, 1),
                                  "covered_pct": round(100 * held(everything, x, min(y, b)) / (min(y, b) - x), 1)})
    # an excursion: readings on one side of the limits, each standing until the next
    runs, i = [], 0
    while i < len(ts):
        j = i
        while j + 1 < len(ts) and side[j + 1] == side[i] and end[j] >= ts[j + 1]:
            j += 1
        if side[i] and end[j] > a:
            runs.append((i, j))
        i = j + 1
    out["excursions"] = []
    now = time.time() * 1000
    for i, j in runs[-MAX_LISTED:]:
        worst = vals[i:j + 1].max() if side[i] > 0 else vals[i:j + 1].min()
        more = j + 1 < len(ts)
        ended = ("back within the limits" if more and side[j + 1] == 0 and end[j] >= ts[j + 1] else "past the other limit" if more and end[j] >= ts[j + 1]
                 else "no readings after" if end[j] < b else "still outside" if b >= now - 60_000 else "still outside when the period ends")
        out["excursions"].append({
            "at_ms": int(ts[i]), "start": ranges.iso(ts[i] / 1000, zone), "end": ranges.iso(end[j] / 1000, zone),
            "hours": round((end[j] - ts[i]) / 3_600_000, 2), "side": "above" if side[i] > 0 else "below", "worst": round(float(worst), 3),
            "ended": ended, "notes": [n for n in notes if ts[i] <= n["at_ms"] < end[j]]})
    out["excursions_total"] = len(runs)
    matched = {id(n) for e in out["excursions"] for n in e["notes"]}
    out["other_notes"] = [{**n, "at": ranges.iso(n["at_ms"] / 1000, zone)} for n in notes if id(n) not in matched and n["at_ms"] >= a]
    out["_trace"] = (ts, vals, end, a, b)
    return out


def _trace(r: dict) -> dict:
    """The record's readings for a small chart: the lowest and highest of each of CHART_BUCKETS even steps, so a
    short excursion in a year still shows; a step with no reading standing is a gap."""
    ts, vals, end, a, b = r["_trace"]
    edges = np.linspace(a, b, CHART_BUCKETS + 1)
    at, got = [], []
    for x, y in pairwise(edges):
        i, j = int(np.searchsorted(ts, x)), int(np.searchsorted(ts, y))
        here = vals[i:j]
        if i and end[i - 1] > x:  # the reading still standing as the step begins
            here = np.append(vals[i - 1], here)
        at += [x / 1000, y / 1000]
        got += [float(here[k]) for k in sorted((here.argmin(), here.argmax()))] if len(here) else [None, None]  # in their order
    lim = r["limits"]
    return {"ts": at, "series": [{"name": f"{r['dis']} ({r['unit']})" if r["unit"] else r["dis"], "values": got}],
            "limits": [(v, f"{side} limit {v:g}{' ' + r['unit'] if r['unit'] else ''}") for side, v in (("low", lim["low"]), ("high", lim["high"])) if v is not None]}


def limits_words(r: dict) -> str:
    lim, u = r["limits"], f" {r['unit']}" if r["unit"] else ""
    if lim["low"] is None and lim["high"] is None:
        return "no limits are set on this point"
    say = (f"{lim['low']:g} to {lim['high']:g}{u}" if None not in (lim["low"], lim["high"]) else
           f"at least {lim['low']:g}{u}" if lim["high"] is None else f"at most {lim['high']:g}{u}")
    return say + (f" ({lim['source']})" if lim["source"] else "")


def render(r: dict, who: str) -> str:
    """The record as one page to print, with a place to sign."""
    from baler.single import dashboards as d

    e, zone = html.escape, r["tz"]
    span = r["resolved"]
    ex = [[r["site_dis"], d._at(x["start"], zone), d._at(x["end"], zone), x["hours"], f"{x['side']}: {x['worst']:g} {r['unit']}", x["ended"],
           "; ".join(n["cause"] for n in x["notes"]) or "not noted", "; ".join(n["action"] for n in x["notes"] if n["action"]) or "not noted"]
          for x in r["excursions"]]
    listed = len(r["excursions"])
    return ("<!DOCTYPE html><html><head><meta charset=utf-8>"
            f"<title>{e(r['dis'])}, {span['first']} to {span['last']}</title><style>{d.REPORT_CSS}</style></head><body><h1>{e(r['dis'])}</h1>"
            f"<p class=meta>{e(', '.join(x for x in (r['site_dis'], r['equip_dis']) if x))} · {span['first']} to {span['last']} ({e(zone)}) · made "
            f"{e(d._at(time.time(), zone))} by {e(who)}</p>"
            + ("<p class=warn><b>PROVISIONAL</b>: the period isn't over</p>" if span.get("partial") else "")
            + (f"<p class=warn><b>CAUTION</b>: {e(r['caution'])}</p>" if r["caution"] else "")
            + f"<p>Limits: <b>{e(limits_words(r))}</b>, as set on the point today.</p>"
            f"<p>Readings cover {d._fmt(r['covered_pct'])} % of the period ({r['readings']:,} readings). "
            f"Outside the limits: {r['excursions_total']} time{'s' if r['excursions_total'] != 1 else ''}, {d._fmt(r['hours_out'])} hours in all."
            + (" Hours with no reading are not counted as within the limits." if (r["covered_pct"] or 0) < 100 else "") + "</p>"
            f"<section class=tile>{d._svg(_trace(r), zone)}</section>"
            "<h2>Month by month</h2>" + d._html_table(
                ["Site", "Month", f"Lowest {r['unit']}", f"Highest {r['unit']}", "Hours outside", "Readings cover (%)"],
                [[r["site_dis"], m["month"], m["lowest"], m["highest"], m["hours_out"], m["covered_pct"]] for m in r["months"]])
            + "<h2>Outside the limits</h2>" + (d._html_table(["Site", "Began", "Ended", "Hours", "Worst", "How it ended", "Cause", "Action taken"], ex) if ex else
                                               "<p class=empty>None in this period.</p>")
            + (f"<p class=note>The last {listed} of {r['excursions_total']} are listed.</p>" if listed < r["excursions_total"] else "")
            + ("<h2>Other notes</h2>" + d._html_table(["At", "Cause", "Action taken"], [[d._at(n["at"], zone), n["cause"], n["action"]] for n in r["other_notes"]])
               if r["other_notes"] else "")
            + "<p style='margin-top:40px'>Reviewed by ______________________________ &nbsp; Date ________________</p></body></html>")


def register(app) -> None:
    from baler.single.app import json_body, require, send_json
    from baler.single.edit import _who

    def _record(h, app, query):
        """(claims, the record), or None with the refusal sent."""
        from baler.single import exports

        claims = require(h, app)
        if not claims:
            return None
        try:
            (rec,) = exports.points_asked(app, access.scope(app, claims), {"point": (query.get("point") or [])[:1]})
        except access.NotFound as exc:
            send_json(h, 404, {"error": str(exc)})
            return None
        r = record(app, rec, (query.get("range") or ["pastYear"])[0].replace(",", ".."))
        if claims.get("role") == "viewer":  # what was done, not who by
            for n in [n for x in r["excursions"] for n in x["notes"]] + r["other_notes"]:
                n["who"] = None
        return claims, r

    @app.route("GET", "/evidence")
    def get_record(h, app, path, query, body):
        got = _record(h, app, query)
        if got:
            r = got[1]
            r.pop("_trace")
            send_json(h, 200, {**r, "limits_words": limits_words(r)})

    @app.route("GET", "/evidence/report")
    def get_report(h, app, path, query, body):
        got = _record(h, app, query)
        if got:
            from baler.single.dashboards import send_page

            send_page(h, render(got[1], _who(app, got[0]) or "a viewer"))

    @app.route("POST", "/evidence/notes")
    def add_note(h, app, path, query, body):
        from baler.single import exports

        claims = require(h, app, "operator")
        if not claims:
            return
        req = json_body(h)
        cause, action = str(req.get("cause") or "").strip(), str(req.get("action") or "").strip()
        at = req.get("at")
        if isinstance(at, bool) or not isinstance(at, (int, float)) or not 0 < at <= time.time() * 1000 or not cause or max(len(cause), len(action)) > MAX_TEXT:
            send_json(h, 400, {"error": f"needs point, at (when the excursion began, in ms), cause, and action (each at most {MAX_TEXT} characters)"})
            return
        try:
            (rec,) = exports.points_asked(app, access.scope(app, claims), {"point": [str(req.get("point") or "")]})
        except access.NotFound as exc:
            send_json(h, 404, {"error": str(exc)})
            return
        with app.pool.connection() as conn:
            nid = conn.execute("INSERT INTO excursion_notes (point_uri, at_ms, cause, action, who, noted_at) VALUES (?,?,?,?,?,?) RETURNING id",
                               (ha.ref_to_uri(rec["id"].id), int(at), cause, action or None, _who(app, claims) or "?", time.time())).fetchone()[0]
        send_json(h, 200, {"id": nid})
