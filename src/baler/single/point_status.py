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
- the rule is on and covers the point, but could not check it as of now (it failed, didn't run, or last ran longer
  ago than its window: unit_health, the one reader of a rule's run, #403): "unknown", "not judged: <the rule>:
  <why>";
- the rule is on and covers the point, and its last word on it was "not judged" (rule_judgement: its chunk or
  worker failed, #404 review r2 H2): "unknown", saying why;
- reporting, but STUCK (#474: stuck(), below): curStatus "fault", curErr "stuck at 21.4 °C since <time>": it reports,
  and its value can't be trusted. Never for a point not reporting (that comes first);
- the rule is on, covers the point and checked it: "ok" (judged, and reporting);
- otherwise "unknown", saying no reporting check covers it, with its last
  reading: a point nothing judges is not called healthy.

The rule's open alarms and the points it covers are read at most every few
seconds (TTL). The SPARQL read path (BALER_RECORD_INDEX=0, an A/B timing aid)
is not overlaid.

STUCK (#474) is one state with one name, "Stuck", distinct from "not reporting": a sensor that keeps reporting
one value. stuck(app) is THE one answer to "which points are stuck", read by every page (the point page through
this overlay, the finding, Today's unit and Alarms through unit_health); none works it out itself. A point is stuck
when, as of now:
- the "Sensor flatlined" rule AS SHIPPED (rule_packs sensor_flat with the pack's own code, any copy of it that is
  on: is_flat_check, the one place that decides it) has an alarm open on it. That rule already decides flatness on
  the point's own readings, once per pass, and leaves out what legitimately holds a value: only sensors (its
  filter: no setpoint, no command), only numbers (no on/off or enum point), at least 12 readings in its 6 h window
  (too few readings: not judged), and never a value held at exactly 0 (a meter reading zero overnight, a stopped
  machine). A copy whose code a person edited is another test, and a copy switched off checks nothing: neither
  calls a point stuck. So a page view never reads a point's history window;
- and the point is a numeric sensor, not a setpoint, command or writable point (its record: a person's copy of the
  rule over another filter still can't call one stuck), and no running total or counter (energy, volume, run
  hours, counts: totaliser(), by tag or unit), whose held value is not exactly 0;
- and it still HOLDS that value: its latest reading within the test's tolerance (FLAT_TOL) of the value it held
  when the test found it (its reading at the alarm's start: history.value_before). One that moved since is not
  stuck now; its finding says "Stuck: not confirmed now" until the rule clears it;
- and it is REPORTING: no open "Sensor not reporting" alarm on it, and a reading within not_reporting_minutes. A
  point not reporting is never called stuck, and a stuck one is never counted as not reporting.
Its words: "Stuck at <the held value and unit> since <when the flatline began>" (or "found <time>" where only
when it was found is known: fault_dates.alarm_starts, the one source of a fault's start). Cost: one indexed query
for the rule's open alarms (alarms_rule), one for those points' latest readings, two for their held values
(history.values_before, #616) and one read of their records, cached for TTL seconds: at 2,000 points a page view costs nothing
more than at 20 unless many of them are flatlined.
"""

from __future__ import annotations

import math
import threading
import time
from datetime import datetime
from zoneinfo import ZoneInfo

TTL = 5.0
RULE = "sensor_stale"
STUCK_RULE = "sensor_flat"  # the rule pack's "Sensor flatlined": what decides a point is stuck (#474)
STUCK_WORD = "Stuck"  # the one name of the state, on every page
_STUCK: dict = {}  # {id(app.pool): (monotonic time read, now, answer)}


def _num(v) -> str:
    """A reading as a person reads it: 21.4, not 21.400000000000002."""
    return f"{round(float(v), 3):g}"


FLAT_TOL = 1e-6  # the flatline test's own tolerance (rule_packs "sensor_flat": max - min below it)
# Totals and counters (#474 review M2): a running total holds still whenever nothing is used (an energy register
# overnight, a water meter, run hours while off, a count). Known the way the code base knows a register (energy.py:
# a meter's `elec energy` point, kWh), by tag or by unit; never stuck.
TOTAL_TAGS = ("energy", "volume", "totalized", "cumulative", "runtime", "count")
TOTAL_UNITS = {"kwh", "mwh", "wh", "gwh", "kvarh", "kvah", "btu", "kbtu", "mbtu", "mmbtu", "therm", "therms", "mj",
               "gj", "kj", "j", "m³", "m3", "l", "liter", "litre", "gal", "gallon", "ft³", "ft3", "ccf", "mcf", "h",
               "hr", "hrs", "hour", "hours", "s", "count", "counts"}


def totaliser(rec: dict, unit: str | None) -> bool:
    """A running total or a counter (energy, volume, run hours, counts), by its tags or its unit: never stuck."""
    return any(t in rec for t in TOTAL_TAGS) or (unit or "").strip().lower() in TOTAL_UNITS


def is_flat_check(r) -> bool:
    """THE one place (#474 review H2) that decides whether a rule is "Sensor flatlined" as shipped: the pack's rule
    with the pack's own code (rule_packs.as_shipped; a threshold set through its own parameters still counts). A
    copy whose code a person edited is another test: its alarms are ordinary alarms and say nothing about stuck."""
    from baler.single import rule_packs

    return r.pack_rule == STUCK_RULE and rule_packs.as_shipped(STUCK_RULE, r.code)


def stuck_rules(app, now: float | None = None) -> set[str]:
    """The keys of every copy of "Sensor flatlined" as shipped that is on (unit_health.rules, the one reader of
    rules; is_flat_check). A copy switched off checks nothing: its open alarms say nothing about stuck (H3)."""
    from baler.single import unit_health

    return {r.key for r in unit_health.rules(app, now or time.time()) if is_flat_check(r) and not r.off}


def stuck(app, now: float | None = None) -> dict[str, dict]:
    """THE one answer (#474) to which points are stuck (see the module's note): {point uri: {"value", "unit",
    "since", "since_known", "words", "rule", "alarm"}}. Cached for TTL seconds."""
    import openhay as oh

    from baler import haystack_api as ha
    from baler.single import fault_dates, history
    from baler.single import findings as fx

    key = id(app.pool)
    got = _STUCK.get(key)
    mono = time.monotonic()
    given = now is not None
    now = now or time.time()
    keys = sorted(stuck_rules(app, now))
    stale_keys = sorted(_stale_rules(app, now))
    with app.pool.connection() as conn:  # what the answer reads changed: an alarm opened or cleared (O(1) and indexed)
        both = keys + stale_keys
        sig = (tuple(keys), conn.execute("SELECT max(id) FROM alarms").fetchone()[0], conn.execute(
            f"SELECT count(*) FROM alarms INDEXED BY alarms_rule WHERE rule_id IN ({','.join('?' * len(both))}) AND "
            "cleared_at IS NULL", both).fetchone()[0] if both else 0)
    if got and mono - got[0] < TTL and got[1] == sig and not given:
        return got[2]
    out: dict[str, dict] = {}
    excluded: dict[str, str] = {}
    if keys:
        with app.pool.connection() as conn:
            q = ",".join("?" * len(keys))
            open_ = {}
            for aid, rid, uri, at in conn.execute(
                    f"SELECT id, rule_id, point_uri, opened_at FROM alarms INDEXED BY alarms_rule WHERE "
                    f"rule_id IN ({q}) AND cleared_at IS NULL ORDER BY opened_at", keys):
                open_.setdefault(uri, (aid, rid, at))
            stale = set()
            if open_ and stale_keys:
                stale = {u for (u,) in conn.execute(
                    f"SELECT DISTINCT point_uri FROM alarms INDEXED BY alarms_rule WHERE rule_id IN "
                    f"({','.join('?' * len(stale_keys))}) AND cleared_at IS NULL", stale_keys)}
            uris = [u for u in open_ if u not in stale]
            last = {}
            for i in range(0, len(uris), 500):
                part = uris[i:i + 500]
                for u, ts, v, unit in conn.execute(f"SELECT uri, last_ts, last_v, unit FROM points WHERE uri IN "
                                                   f"({','.join('?' * len(part))})", part):
                    last[u] = (ts / 1000 if ts is not None else None, v, unit)
        limit = now - fx.settings(app)["not_reporting_minutes"] * 60
        uris = [u for u in uris if (last.get(u) or (None,))[0] is not None and last[u][0] >= limit
                and last[u][1] is not None]
        recs = {}
        if uris:
            try:
                for r in app.backend.read_ids([oh.Ref(ha.uri_to_ref(u)) for u in uris]):
                    if r:
                        recs[ha.ref_to_uri(r["id"].id)] = r
            except Exception:  # noqa: BLE001 - records not readable: nothing is called stuck on a guess
                recs = {}
        units = {}
        for u in uris:
            r = recs.get(u)
            if r is None:
                continue
            if "sensor" not in r or any(t in r for t in ("sp", "cmd", "writable")):
                excluded[u] = "a setpoint or command holds a value"
                continue
            if r.get("kind") not in (None, "Number"):
                excluded[u] = "an on/off or text point holds a value"
                continue
            unit = last[u][2] or (r.get("unit") if isinstance(r.get("unit"), str) else None)
            if totaliser(r, unit):  # a running total holding still is nothing used: never stuck (M2)
                excluded[u] = "a running total holds still while nothing is used"
            else:
                units[u] = unit
        # L2: the value it is stuck at is the value it held when the flatline test found it (its reading then, not
        # the alarm's text); a reading since that differs by more than the test's tolerance is a sensor moving
        # again: not stuck now (its finding says "Stuck: not confirmed now" until the rule clears it)
        held = {}
        with app.pool.connection() as conn:  # every held value in one read (#616), not two reads an alarm
            before = history.values_before(conn, [(u, int(open_[u][2] * 1000) + 1) for u in units])
            for u in units:
                vb = before.get(u)
                v = vb[1] if vb else None
                if not isinstance(v, (int, float)) or isinstance(v, bool) or math.isnan(v):
                    continue
                if v == 0:
                    excluded[u] = "a reading held at 0"
                elif abs(float(last[u][1]) - float(v)) <= FLAT_TOL:
                    held[u] = float(v)
        starts = fault_dates.alarm_starts(app, [open_[u][0] for u in held])
        zones: dict = {}
        pm = fx._point_map(app)
        for u, value in held.items():
            r, unit = recs[u], units[u]
            aid, rid, _at = open_[u]
            t, ok = starts.get(aid, (None, False))
            site = (pm.get(u) or (None, None))[1]
            tz = zones[site] if site in zones else zones.setdefault(site, fx.site_tz(app, site))
            at = f"{STUCK_WORD} at {_num(value)}{' ' + unit if unit else ''}"
            out[u] = {"value": value, "unit": unit, "since": t, "since_known": ok, "rule": rid, "alarm": aid,
                      "words": f"{at} {fault_dates.words(t, ok, tz)}" if t is not None else at,
                      "dis": str(r.get("dis") or u.rsplit("/", 1)[-1])}
    _STUCK[key] = (mono, sig, out, excluded)
    return out


def not_stuck(app) -> dict[str, str]:
    """{point uri: why it is never stuck} for the points the flatline test has an alarm open on that stuck() leaves
    out by what they are (a setpoint or command, an on/off point, a running total, a reading held at 0): what a
    finding over such a point says instead of "Stuck". From stuck()'s own answer, as of its last read."""
    stuck(app)
    got = _STUCK.get(id(app.pool))
    return got[3] if got else {}


def _stale_rules(app, now: float) -> set[str]:
    from baler.single import unit_health

    return {r.key for r in unit_health.rules(app, now) if r.pack_rule == RULE and not r.off}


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
        self._missed: dict[str, tuple] = {}
        self._busy = threading.local()
        self._unjudged: dict[str, str] = {}
        self._stuck: dict[str, dict] = {}

    def _refresh(self) -> None:
        now = time.monotonic()
        if now - self._at < TTL:
            return
        if getattr(self._busy, "on", False):
            return  # a read the refresh itself makes (a rule's filter): the records' URIs, not their status, matter
        with self._lock:
            if now - self._at < TTL:
                return
            from baler.single import unit_health

            # every copy of the rule (a site's own, a narrowed one, one moved to a calc), and what each could not
            # check as of now: the one reader (unit_health), never this module's own reading of a rule's run
            self._busy.on = True
            try:
                on, covered, missed = unit_health.reporting_check(self.app, time.time(), RULE)
                keys = [r.key for r in unit_health.rules(self.app, time.time()) if r.pack_rule == RULE and not r.off]
                stuck_now = stuck(self.app)  # #474: the one answer, as every other page reads it
            finally:
                self._busy.on = False
            with self.app.pool.connection() as conn:
                stale = {row[0] for k in keys for row in conn.execute(
                    "SELECT DISTINCT point_uri FROM alarms WHERE rule_id = ? AND cleared_at IS NULL", (k,))}
                # each copy's last word on each point (#404 review r2 H2): one it ran but did not judge is not "ok"
                unjudged = {u: why for k in keys for u, why in conn.execute(
                    "SELECT point_uri, reason FROM rule_judgement WHERE rule_id = ? AND judged = 0", (k,))}
            self._on, self._stale, self._covered, self._missed, self._unjudged, self._stuck, self._at = (
                on, stale, covered, missed, unjudged, stuck_now, now)

    def status(self, uri: str, rec: dict) -> tuple[str, str | None]:
        """(curStatus, curErr or None) for a point record with history."""
        self._refresh()
        last = rec.get("hisEnd")
        ts = last.timestamp() if isinstance(last, datetime) else None
        when = local(ts, rec.get("tz") if isinstance(rec.get("tz"), str) else None)
        if uri in self._stale:
            return "stale", f"not reporting since {when}" if when else "not reporting"
        if uri in self._stuck:  # #474: reporting, its value can't be trusted (Haystack's "fault", never "ok")
            w = self._stuck[uri]["words"]
            return "fault", w[:1].lower() + w[1:]
        miss = self._missed.get(uri) or self._missed.get("*")
        if self._on and miss:  # the rule covers it but could not check it as of now: not judged, never "ok"
            name, why, since = miss  # its time in the point's site zone, as its last reading is said
            since = local(since, rec.get("tz") if isinstance(rec.get("tz"), str) else None)
            words = f"{name}: {why}" + (f", since {since}" if since else "")
            return "unknown", f"no reporting check: not judged: {words}" + (f"; last reading {when}" if when else "")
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
