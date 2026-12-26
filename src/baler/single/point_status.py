"""
A point's curStatus says whether it is reporting, by the same judgement as the
"Sensor not reporting" rule (rule_packs sensor_stale), never "ok" on its own.

Haystack's record builder (haystack_api.build_records, shared with the
Postgres stack) sets curStatus "ok" on any point with history, however old its
last reading: a controller dead for six hours read "ok" (integrator acceptance
A9, the dead-vs-healthy class). Staleness moves with the clock, not with
writes, so it can't live in the record cache: it is laid over the records as
they are read (RecordIndex.get), on a copy, and the cache is never changed.

For a point with history:
- an open "Sensor not reporting" alarm on it: curStatus "stale", curErr
  "not reporting since <its last reading, in the site's zone>" (the findings'
  words);
- the rule is on and covers the point, and its last word on it was "not judged" (rule_judgement: its chunk or
  worker failed, #404 review r2 H2): "unknown", saying why;
- the rule is on and covers the point: "ok" (judged, and reporting);
- otherwise "unknown", saying no reporting check covers it, with its last
  reading: a point nothing judges is not called healthy.

The rule's open alarms and the points it covers are read at most every few
seconds (TTL). The SPARQL read path (BALER_RECORD_INDEX=0, an A/B timing aid)
is not overlaid.
"""

from __future__ import annotations

import threading
import time
from datetime import datetime
from zoneinfo import ZoneInfo

TTL = 5.0
RULE = "sensor_stale"


def local(ts: float | None, tz: str | None) -> str | None:
    """A time as the site reads it, with its zone named: "2026-12-24 07:42 EST"."""
    from baler.single import tagbase

    if ts is None:
        return None
    zone = ZoneInfo((tagbase.iana(tz) if tz else None) or "UTC")
    d = datetime.fromtimestamp(ts, zone)
    return d.strftime("%Y-%m-%d %H:%M ") + (d.tzname() or str(zone))


class Overlay:
    def __init__(self, app):
        self.app = app
        self._lock = threading.Lock()
        self._at = -TTL
        self._on = False
        self._stale: set[str] = set()
        self._covered: set[str] = set()
        self._unjudged: dict[str, str] = {}

    def _refresh(self) -> None:
        now = time.monotonic()
        if now - self._at < TTL:
            return
        with self._lock:
            if now - self._at < TTL:
                return
            from baler import haystack_api as ha
            from baler import hisquery

            with self.app.pool.connection() as conn:  # every enabled copy of the rule (a site's own, a narrowed one)
                rules = conn.execute("SELECT id, filter FROM rules WHERE pack_rule = ? AND enabled = 1 ORDER BY id",
                                     (RULE,)).fetchall()
                stale = {row[0] for r in rules for row in conn.execute(
                    "SELECT DISTINCT point_uri FROM alarms WHERE rule_id = ? AND cleared_at IS NULL", (r[0],))}
                unjudged = {u: why for r in rules for u, why in conn.execute(
                    "SELECT point_uri, reason FROM rule_judgement WHERE rule_id = ? AND judged = 0", (r[0],))}
            covered: set[str] = set()
            for r in rules:
                try:  # as stored, never through this overlay: its own refresh can't wait on itself
                    covered |= set(self.app.backend.records.match(
                        ha._decode_refs(hisquery.parse_query(r[1]).filter), live=False) or [])
                except Exception:  # noqa: BLE001, S110 - a filter the index can't read: nothing it covers is judged
                    pass
            self._on, self._stale, self._covered, self._unjudged, self._at = bool(rules), stale, covered, unjudged, now

    def status(self, uri: str, rec: dict) -> tuple[str, str | None]:
        """(curStatus, curErr or None) for a point record with history."""
        self._refresh()
        last = rec.get("hisEnd")
        ts = last.timestamp() if isinstance(last, datetime) else None
        when = local(ts, rec.get("tz") if isinstance(rec.get("tz"), str) else None)
        if uri in self._stale:
            return "stale", f"not reporting since {when}" if when else "not reporting"
        if self._on and uri in self._covered and uri in self._unjudged:  # covered, but not judged: not "ok"
            why = f"the Sensor not reporting rule did not judge it: {self._unjudged[uri] or 'not judged'}"
            return "unknown", why + (f"; last reading {when}" if when else "")
        if self._on and uri in self._covered:
            return "ok", None
        why = ("the Sensor not reporting rule is off" if not self._on
               else "the Sensor not reporting rule doesn't cover this point")
        return "unknown", f"no reporting check: {why}" + (f"; last reading {when}" if when else "")

    def apply(self, recs: dict) -> dict:
        """The records, each point with history given its status; a changed record is a copy."""
        out = {}
        for u, rec in recs.items():
            if "point" in rec and "his" in rec:
                st, err = self.status(u, rec)
                if rec.get("curStatus") != st or rec.get("curErr") != err:
                    rec = type(rec)({**{k: v for k, v in rec.items() if k != "curErr"}, "curStatus": st,
                                     **({"curErr": err} if err else {})})
            out[u] = rec
        return out
