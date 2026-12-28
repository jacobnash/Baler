"""Point writes and schedules for single-node Baler, through Windrow's
command channel.

A write goes to the Windrow instance that owns the point. Windrow puts
`windrowSite`/`windrowInstance` on each equipment's tags, and the point's
id is its MQTT topic. The command is published on the embedded broker as
`cmd/<site>/<instance>/point-write`, and the write counts once Windrow's
result says the controller accepted it (baler.point_write.Commander).

    POST /writes {point, value, level=8, minutes?, reason}   operator
    POST /writes {point, action: "relinquish", level, reason}   operator: ends that level (a missing or
         null value is refused, never read as a relinquish)
    GET  /writes?point=@id      Baler's priority array for it, the route, the audit
    GET  /writes/active         every level Baler holds, soonest expiry first
    GET  /writes/in-hand        by site: every point held at a manual level at the controller, and every level Baler
                                holds: since when, by whom where known, the value (#399)
    GET  /writes/audit?point=&limit=   who wrote what, when, why, and what came back; via=write leaves the mutes
                                       out, site= is one connector's command switch and settings
    GET  /schedules?equip=@id   the schedules and calendars on its controller, read now
    POST /schedules {equip, object, weekly?, exceptions?, default?, minutes?, reason}   operator
    POST /schedules/revert {id}   put a schedule back as it was before Baler's write
    GET  /schedules/writes      Baler's schedule writes and their state
    GET  /writes/sites          each Windrow site: commands on or off, the operators' band, life safety
    POST /writes/sites {site, enabled?, high_levels?, life_safety?, operator_min?, operator_max?, reason}   admin

Overrides expire. A write with `minutes` is relinquished (value null at the
same level) when its time is up. Windrow doesn't revert anything itself;
its `expires_at` only stops a stale command from landing late. A schedule
write with `minutes` is written back to what the controller held before.
If the controller's schedule changed in the meantime (someone else edited
it), Baler doesn't overwrite that: the write is marked `conflict` and says
so.

Every write, relinquish, expiry and revert is in `write_audit`, whether
it succeeded or not:
- who (user email, API key name, or "expiry");
- the level and value, and the value before;
- why;
- what Windrow answered (the value read back, or the error).

Haystack pointWrite takes this same path, so it's audited too.

The write floor: levels 1-7 (life safety, critical equipment control, minimum on/off and the levels between)
are refused for every caller, admins included, until an admin turns high levels on for the site (high_levels,
with a reason, audited as every site setting is). It is a second gate, on top of commands being off for a site
until an admin turns them on. Levels 1 and 2 also need life_safety. With high levels off the operators' band
stays within 8-16. Relinquishing a level Baler itself holds is never stopped by the floor (putting things back
is safer), so a hold made before the floor can still be ended.

Rules: levels 1-16. A write with no duration ends after 60 minutes
(DEFAULT_MINUTES); one that never ends is asked for explicitly
(`permanent`), by an admin, and listed as permanent. Durations go up to 7
days. Haystack pointWrite takes a duration only at level 8, as the spec
and Haxall have it; at any other level, and at 8 without one, Baler's
60-minute default applies anyway - unlike SkySpark, where such a write
stays until someone relinquishes it.

Level 17 is no priority slot but the object's relinquish default: the
value when every level is empty. Changing it is its own admin action
(POST /writes/default, and Haystack pointWrite at 17): untimed, audited
with the value it replaced (Windrow reads it before writing), so it can
be put back.

Numbers must be finite: NaN and infinities pass every range comparison
(each is false), so they're refused before the range check.

Devices on the embedded broker reach only their own site's command tree
(baler.single.mqtt.TopicAcl), so one site's credentials can't command
another's.

Guard rails (on every path: the UI, the API, Haystack pointWrite):
- Off by default. Commands are refused for a Windrow site until an admin
  turns them on for it (POST /writes/sites, audited). BALER_WRITES=off
  refuses every command on this server, and turning them on too: an
  analytics-only install can't command anything.
- Levels. Operators write in a band (default 8-16) and 17, the
  relinquish default; admins 3-17. Levels 1 and 2 (life safety) are
  refused unless the site allows them, and then only to admins.
- Limits. The value must fit the point: a number for kind Number, within
  minVal/maxVal; active/inactive for Bool; one of the `enum` states.
- Rate and reach. One user or API key may send BALER_WRITE_RATE_PER_MIN
  commands a minute (default 20) and command BALER_WRITE_MAX_POINTS
  distinct points in 15 minutes (default 10); past either, an admin must
  confirm (the refusal says needs_confirm, and when the rate frees up, with
  Retry-After). A relinquish is never capped: it makes things safer.
  Refusals are audited (action "refused"): every one, with who (or "not signed in"), the client
  address and the way in (ui or haystack), including a role check that stopped the request
  (refused_at_the_door). A site can ask for a real reason (require_reason) from the UI.
- Expiry when Baler was down: the first sweep runs at start-up, and the
  audit says how late an expiry was.
"""

from __future__ import annotations

import contextlib
import datetime as dt
import json
import math
import os
import re
import threading
import time
import uuid
from urllib.parse import urlsplit

import openhay as oh

from baler import haystack_api as ha
from baler import point_write as pw
from baler.single import ranges, write_guard

MAX_MINUTES = 7 * 24 * 60
DEFAULT_MINUTES = 60.0
DEFAULT_LEVEL = 17  # the relinquish default: set apart from the priority levels
SWEEP_S = float(os.environ.get("BALER_WRITES_SWEEP_S") or 15)
RATE_PER_MIN = int(os.environ.get("BALER_WRITE_RATE_PER_MIN") or 20)
MAX_POINTS = int(os.environ.get("BALER_WRITE_MAX_POINTS") or 10)
REACH_WINDOW_S = 15 * 60
OPERATOR_BAND = (8, 16)
ADMIN_FLOOR = 3  # 1 and 2 only where a site allows life safety
WRITE_FLOOR = 8  # below it (1-7) only where a site has high levels on
LEVEL_MEANING = {
    1: "manual life safety", 2: "automatic life safety", 3: "available", 4: "available",
    5: "critical equipment control", 6: "minimum on/off", 7: "available", 8: "manual operator",
    9: "available", 10: "available", 11: "available", 12: "available", 13: "available", 14: "available",
    15: "available", 16: "available (often the controller's own schedule)", 17: "relinquish default",
}
# the levels that put a point in hand, whoever set them (#399): 8 (a person), and those above it that a program or a
# schedule doesn't use. Not 6, the object's own minimum on/off timer, nor 9-16, where controllers' programs write
IN_HAND = (1, 2, 3, 4, 5, 7, 8)
COMMANDS = ("write", "relinquish", "pointWrite", "schedule", "schedule revert", "set default")


def hard_off() -> bool:
    return (os.environ.get("BALER_WRITES") or "").strip().lower() in ("off", "0", "false", "no")

SCHEMA = """
CREATE TABLE IF NOT EXISTS point_write_levels (
    point_uri TEXT NOT NULL, level INTEGER NOT NULL, value TEXT NOT NULL, who TEXT, reason TEXT,
    written_at REAL NOT NULL, expires_at REAL, PRIMARY KEY (point_uri, level)
);
CREATE INDEX IF NOT EXISTS point_write_levels_exp ON point_write_levels (expires_at);
CREATE TABLE IF NOT EXISTS write_audit (
    id INTEGER PRIMARY KEY, ts REAL NOT NULL, who TEXT, action TEXT NOT NULL, target TEXT NOT NULL,
    level INTEGER, value TEXT, before TEXT, expires_at REAL, reason TEXT, ok INTEGER NOT NULL,
    error TEXT, result TEXT, actor TEXT, ip TEXT, via TEXT
);
CREATE INDEX IF NOT EXISTS write_audit_target ON write_audit (target, ts);
CREATE TABLE IF NOT EXISTS write_sites (
    site TEXT PRIMARY KEY, enabled INTEGER NOT NULL, life_safety INTEGER NOT NULL DEFAULT 0,
    operator_min INTEGER NOT NULL DEFAULT 8, operator_max INTEGER NOT NULL DEFAULT 16,
    changed_by TEXT, changed_at REAL, reason TEXT, require_reason INTEGER NOT NULL DEFAULT 0,
    high_levels INTEGER NOT NULL DEFAULT 0
);
CREATE TABLE IF NOT EXISTS point_priority (
    point_uri TEXT PRIMARY KEY, active INTEGER, levels TEXT NOT NULL, ts REAL NOT NULL, since TEXT
);
CREATE TABLE IF NOT EXISTS schedule_writes (
    id TEXT PRIMARY KEY, equip_uri TEXT NOT NULL, site TEXT NOT NULL, instance TEXT NOT NULL,
    connection TEXT NOT NULL, object TEXT NOT NULL, before TEXT NOT NULL, after TEXT NOT NULL,
    who TEXT, reason TEXT, written_at REAL NOT NULL, revert_at REAL, state TEXT NOT NULL,
    ended_at REAL, note TEXT
);
"""


class WriteError(ValueError):
    """A write refused here (bad level, no route, a guard rail) or by the site. `status` is the
    HTTP answer; `extra` goes in the error body (needs_confirm)."""

    def __init__(self, msg: str, status: int = 400, **extra):
        super().__init__(msg)
        self.status = status
        self.extra = extra
        self.audited = False  # set once a refusal or failure is in write_audit, so it's there once


def real_reason(reason: str | None) -> bool:
    """What a site that asks for a real reason accepts: a few words saying what and why, not a
    placeholder. At least 10 characters and two words with letters in them."""
    text = " ".join((reason or "").split())
    words = [w for w in text.split(" ") if any(c.isalpha() for c in w)]
    return len(text) >= 10 and len(words) >= 2 and text.lower() not in FILLER_REASONS


FILLER_REASONS = {"test test", "no reason", "for testing", "just because", "asdf asdf", "n/a n/a"}


def audited(action: str):
    """Writes' public commands: a refusal raised before the command was looked at (a bad level, no
    such point, a missing reason) goes in the audit too, with who and from where (QA writes 6)."""
    def wrap(fn):
        import functools
        import inspect

        @functools.wraps(fn)
        def inner(self, target, *a, **k):
            try:
                return fn(self, target, *a, **k)
            except WriteError as exc:
                by = k.get("by")
                if not exc.audited:
                    # what was typed and sent, not the error's words (QA regression 6): a NaN is recorded as NaN
                    sent = inspect.signature(fn).bind_partial(self, target, *a, **k).arguments
                    why = sent.get("reason", sent.get("why"))
                    self.audit(by["who"] if by else k.get("who") or "baler", "refused",
                               f"site:{target}" if action == "site settings" else _target(target),
                               sent.get("level") if isinstance(sent.get("level"), int) else None,
                               value=sent.get("value"), reason=why if isinstance(why, str) else None,
                               ok=False, error=f"{action}: {exc}", by=by)
                    exc.audited = True
                raise
        return inner
    return wrap


def _target(ref) -> str:
    """The audit's target for an id as a caller sent it. Anything that isn't a record's id is marked so: it can't
    read as `site:...`, a connector's command switch."""
    text = str(ref or "")
    uri = ha.ref_to_uri(text) if text.startswith(("@", "urn:")) else text
    return uri if uri.startswith("urn:") else f"not an id: {text}" if text else "(none given)"


def actor(app, claims: dict | None, handler=None) -> dict | None:
    """Who is commanding, from verified claims: the audit's `who`, the key rate limits count
    against (a user, or one API key), the role, and where from: the client address and the way
    in (`ui`, or `haystack`, whose handler puts both on the claims)."""
    if not claims:
        return None
    from baler.single.accounts import client_ip
    from baler.single.edit import _who

    key = f"key:{claims.get('jti')}" if claims.get("kind") == "api_key" else f"user:{claims.get('sub')}"
    return {"who": _who(app, claims), "key": key, "role": claims.get("role"),
            "ip": claims.get("_ip") or (client_ip(handler) if handler is not None else None),
            "via": claims.get("_via") or "ui"}


def allowed_levels(role: str | None, site: dict) -> list[int]:
    floor = WRITE_FLOOR if not site.get("high_levels") else 1 if site.get("life_safety") else ADMIN_FLOOR
    if role == "admin":
        return list(range(floor, 17))
    if role == "operator":
        return list(range(max(floor, site["operator_min"]), site["operator_max"] + 1))
    return []


def _num(v):
    if isinstance(v, oh.Number):
        return v.val
    return v if isinstance(v, (int, float)) and not isinstance(v, bool) else None


def check_value(rec: dict, value):
    """The value as the point takes it, or WriteError saying why not."""
    name = rec.get("dis") or (rec.get("id").dis if isinstance(rec.get("id"), oh.Ref) else None) or "the point"
    if isinstance(value, float) and not math.isfinite(value):
        raise WriteError(f"{name} can't be given {value!r}: only a finite number")
    kind = rec.get("kind")
    states = [x.strip() for x in rec["enum"].split(",")] if isinstance(rec.get("enum"), str) else None
    if states:
        if isinstance(value, str) and value.strip() in states:
            return states.index(value.strip()) + 1
        if isinstance(value, (int, float)) and not isinstance(value, bool) and float(value).is_integer() \
                and 1 <= value <= len(states):
            return int(value)
        raise WriteError(f"{name} takes one of {', '.join(states)}; got {value!r}")
    if kind == "Bool":
        t = str(value).strip().lower()
        if value is True or t in ("active", "on", "true", "1"):
            return True
        if value is False or t in ("inactive", "off", "false", "0"):
            return False
        raise WriteError(f"{name} is on/off (active or inactive); got {value!r}")
    if kind == "Number" or str(rec.get("bacnetObjectType") or "").startswith("analog") \
            or rec.get("minVal") is not None or rec.get("maxVal") is not None:
        # a range is a number's, whatever else the point says it is: taking kind or bacnetObjectType away
        # doesn't take the admin's minVal/maxVal with it
        if isinstance(value, bool):
            raise WriteError(f"{name} takes a number; got {value!r}")
        try:
            x = float(value)
        except (TypeError, ValueError):
            raise WriteError(f"{name} takes a number; got {value!r}") from None
        if not math.isfinite(x):  # before the range check: NaN passes every comparison
            raise WriteError(f"{name} can't be given {value!r}: only a finite number")
        lo, hi = _num(rec.get("minVal")), _num(rec.get("maxVal"))
        unit = rec.get("unit") or ""
        if lo is not None and x < lo or hi is not None and x > hi:
            rng = f"{'' if lo is None else f'{lo:g}'}–{'' if hi is None else f'{hi:g}'}{(' ' + unit) if unit else ''}"
            raise WriteError(f"{x:g} is outside {name}'s range ({rng}, from its minVal/maxVal tags)")
        return int(x) if x.is_integer() and isinstance(value, int) else x
    return value


def _j(v) -> str:
    return json.dumps(v, default=str)


def _plain(v):
    """A Haystack value as the JSON Windrow takes: a number, bool, string or null."""
    if isinstance(v, oh.Number):
        return v.val
    if v is None or isinstance(v, (bool, int, float, str)):
        return v
    raise WriteError(f"can't write {type(v).__name__} values")


WEEKDAYS = ("monday", "tuesday", "wednesday", "thursday", "friday", "saturday", "sunday")
_TIME = re.compile(r"([01]\d|2[0-3]):[0-5]\d(:[0-5]\d(\.\d+)?)?")
# A BACnet calendar date: each field a number or * (any); month odd/even, day last/odd/even (Windrow's format)
_BDATE = re.compile(r"(\d{4}|\*)-(\d{1,2}|\*|odd|even)-(\d{1,2}|\*|last|odd|even)")


def _bacnet_date(text, where: str):
    """A calendar date's fields, checked: a real date when fully given (2026-02-30 isn't), else its
    fields in range. Returns a datetime.date when fully given, else None (a pattern: can't be ordered)."""
    m = _BDATE.fullmatch(text) if isinstance(text, str) else None
    if not m:
        raise WriteError(f"{where} is a date like 2026-12-25 (* for any year, month or day), not {text!r}")
    y, mo, d = m.groups()
    if mo.isdigit() and not 1 <= int(mo) <= 12 or d.isdigit() and not 1 <= int(d) <= 31:
        raise WriteError(f"{where}: {text!r} has no such month or day")
    if y.isdigit() and mo.isdigit() and d.isdigit():
        try:
            return dt.date(int(y), int(mo), int(d))
        except ValueError:
            raise WriteError(f"{where}: {text} is not a date") from None
    return None


def _date_range(pair, where: str) -> None:
    if not isinstance(pair, list) or len(pair) != 2:
        raise WriteError(f"{where} is [start date, end date], like [\"2026-01-01\", \"2026-12-31\"]")
    a, b = _bacnet_date(pair[0], f"{where} start"), _bacnet_date(pair[1], f"{where} end")
    if a and b and b < a:  # the controller would take it and the schedule would never apply (QA R1)
        raise WriteError(f"{where} ends before it starts: {pair[0]} to {pair[1]}")


def _period(period, where: str) -> None:
    """An exception's period: {date}, {date_range}, {week_n_day} or {calendar}, as Windrow takes them."""
    if not isinstance(period, dict) or len(period) != 1:
        raise WriteError(f"{where} is one of {{date}}, {{date_range}}, {{week_n_day}}, {{calendar}}")
    (kind, value), = period.items()
    if kind == "date":
        _bacnet_date(value, where)
    elif kind == "date_range":
        _date_range(value, where)
    elif kind == "week_n_day":
        if not isinstance(value, dict) or set(value) - {"month", "week", "weekday"}:
            raise WriteError(f"{where}: week_n_day is {{month, week, weekday}}, each null for any")
        mo, wk, wd = value.get("month"), value.get("week"), value.get("weekday")
        if mo is not None and (isinstance(mo, bool) or not isinstance(mo, int) or not 1 <= mo <= 14):
            raise WriteError(f"{where}: week_n_day month is 1-12 (13 odd months, 14 even) or null, not {mo!r}")
        if wk is not None and (isinstance(wk, bool) or not isinstance(wk, int) or not 1 <= wk <= 6):
            raise WriteError(f"{where}: week_n_day week is 1-5 (6 the last seven days) or null, not {wk!r}")
        if wd is not None and wd not in WEEKDAYS:
            raise WriteError(f"{where}: week_n_day weekday is monday to sunday or null, not {wd!r}")
    elif kind == "calendar":
        if not isinstance(value, str) or not re.fullmatch(r"calendar,\d+", value):
            raise WriteError(f"{where}: calendar is a calendar object like \"calendar,1\"")
    else:
        raise WriteError(f"{where}: no such period {kind!r}: one of date, date_range, week_n_day, calendar")


def check_schedule(fields: dict) -> None:
    """A schedule write's shape, in plain words, before it goes to the controller: 400 here rather
    than a round trip and a 502 (QA writes 7). Windrow checks the values against what the schedule
    drives (active/inactive, a number, a state), which needs the object read; it says `invalid`."""
    def times(entries, where):
        if not isinstance(entries, list):
            raise WriteError(f"{where} is a list of {{time, value}}")
        for i, e in enumerate(entries):
            if not isinstance(e, dict) or set(e) != {"time", "value"}:
                raise WriteError(f"{where}[{i}] is {{time, value}}")
            if not isinstance(e["time"], str) or not _TIME.fullmatch(e["time"]):
                raise WriteError(f"{where}[{i}].time is a time of day like 07:30, not {e['time']!r}")
    if "weekly" in fields:
        weekly = fields["weekly"]
        if not isinstance(weekly, dict) or set(weekly) != set(WEEKDAYS):
            raise WriteError("weekly has all seven days, monday to sunday, each a list of {time, value}")
        for day in WEEKDAYS:
            times(weekly[day], f"weekly.{day}")
    if "exceptions" in fields:
        ex = fields["exceptions"]
        if not isinstance(ex, list):
            raise WriteError("exceptions is a list of {period, priority, times}")
        for i, e in enumerate(ex):
            if not isinstance(e, dict) or "period" not in e or set(e) - {"period", "priority", "times"}:
                raise WriteError(f"exceptions[{i}] is {{period, priority, times}}")
            pr = e.get("priority", 16)
            if isinstance(pr, bool) or not isinstance(pr, int) or not 1 <= pr <= 16:
                raise WriteError(f"exceptions[{i}].priority is a whole number 1-16, not {pr!r}")
            times(e.get("times") or [], f"exceptions[{i}].times")
            _period(e["period"], f"exceptions[{i}].period")
    if "effective_period" in fields:
        _date_range(fields["effective_period"], "effective_period")


class Writes:
    def __init__(self, app, commander=None):
        self.app = app
        self._commander = commander
        self._lock = threading.Lock()
        self._seen_priority: dict = {}

    # ------------------------------------------------------------ commands
    @property
    def commander(self):
        if self._commander is None:
            if getattr(self.app, "mqtt", None) is None:  # not up yet (or off): try again later, don't fall back
                raise WriteError("no MQTT broker running here, so no route to the BACnet driver", 503)
            self._commander = make_commander(self.app)
        return self._commander

    def _route(self, equip_uri: str | None, what: str) -> tuple[str, str]:
        with self._settled():
            equip = self.app.backend.read_ids([oh.Ref(ha.uri_to_ref(equip_uri))])[0] if equip_uri else None
        site, inst = (equip or {}).get("windrowSite"), (equip or {}).get("windrowInstance")
        if not isinstance(site, str) or not isinstance(inst, str):
            raise WriteError(f"no command route for {what}: its equipment has no windrowSite/windrowInstance "
                             "(the BACnet driver has no site id, or isn't connected)")
        return site, inst

    def _settled(self):
        """The graph's write lock while a command reads its point and route: a write the guard is putting back
        (write_guard: made, then undone) is never read half-way."""
        return getattr(self.app.store, "_write", None) or contextlib.nullcontext()

    def point(self, ref: str) -> tuple[str, dict]:
        uri = ha.ref_to_uri(ref)
        with self._settled():
            recs = self.app.backend.read_ids([oh.Ref(ha.uri_to_ref(uri))])
        if not recs or recs[0] is None or not uri.startswith("urn:point:"):
            raise WriteError(f"no such point: {ref}")
        return uri, recs[0]

    def audit(self, who, action, target, level=None, value=None, before=None, expires_at=None, reason=None,
              ok=True, error=None, result=None, key=None, by: dict | None = None) -> None:
        """One row of write_audit. `by` (actor()) supplies the key, the client address and the way in."""
        if by is not None:
            key = key or by.get("key")
        if isinstance(value, float) and not math.isfinite(value):  # as sent: the API's JSON would make it null
            value = "NaN" if math.isnan(value) else "Infinity" if value > 0 else "-Infinity"
        try:
            v = None if value is None else _j(value)
        except (TypeError, ValueError):
            v = _j(repr(value))  # a refused value that isn't JSON (a set, bytes) is still recorded
        with self.app.pool.connection() as conn:
            conn.execute("INSERT INTO write_audit (ts, who, action, target, level, value, before, expires_at, reason, "
                         "ok, error, result, actor, ip, via) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                         (time.time(), who, action, target, level if isinstance(level, int) else None, v,
                          None if before is None else _j(before), expires_at, reason, int(ok), error,
                          None if result is None else _j(result), key, by and by.get("ip"), by and by.get("via")))

    # ------------------------------------------------------------ guard rails
    def site(self, site: str) -> dict:
        """A Windrow site's command settings; a site no admin has turned on is off."""
        with self.app.pool.connection() as conn:
            row = conn.execute("SELECT enabled, life_safety, operator_min, operator_max, changed_by, changed_at, reason, "
                               "require_reason, high_levels FROM write_sites WHERE site = ?", (site,)).fetchone()
        d = {"site": site, "enabled": False, "life_safety": False, "operator_min": OPERATOR_BAND[0],
             "operator_max": OPERATOR_BAND[1], "changed_by": None, "changed_at": None, "reason": None,
             "require_reason": False, "high_levels": False}
        if row:
            d.update(zip(("enabled", "life_safety", "operator_min", "operator_max", "changed_by", "changed_at", "reason",
                          "require_reason", "high_levels"), row))
            d["enabled"], d["life_safety"] = bool(d["enabled"]), bool(d["life_safety"])
            d["require_reason"], d["high_levels"] = bool(d["require_reason"]), bool(d["high_levels"])
        d["enabled"] = d["enabled"] and not hard_off()
        d["hard_off"] = hard_off()
        return d

    def sites(self) -> list[dict]:
        """Every Windrow site Baler has equipment from or settings for."""
        names = {r.get("windrowSite") for r in self.app.backend.read_filter("equip and windrowSite", None)}
        with self.app.pool.connection() as conn:
            names |= {r[0] for r in conn.execute("SELECT site FROM write_sites").fetchall()}
        return [self.site(n) for n in sorted(n for n in names if isinstance(n, str))]

    def described(self, site: str, scope) -> dict:
        """site(), with what its switch reaches in the customer's words: `serves` is the sites whose equipment it
        carries commands for, `unplaced` how many of its equipment are on no site, both only as far as `scope`
        (the caller's, access.scope) reaches: it has no default, so none is forgotten."""
        eq = [r for r in self.app.backend.read_filter("equip and windrowSite", None, scope) if r.get("windrowSite") == site]
        ids = sorted({r["siteRef"].id for r in eq if isinstance(r.get("siteRef"), oh.Ref)})
        recs = self.app.backend.read_ids([oh.Ref(i) for i in ids]) if ids else []
        return {**self.site(site), "serves": [{"id": i, "dis": _dis(r) or i, "tz": ranges.record_zone(self.app, r)} for i, r in zip(ids, recs)],
                "unplaced": sum(1 for r in eq if not isinstance(r.get("siteRef"), oh.Ref))}

    @audited("site settings")
    def set_site(self, site: str, by: dict, reason: str, enabled: bool | None = None, life_safety: bool | None = None,
                 operator_min: int | None = None, operator_max: int | None = None,
                 require_reason: bool | None = None, high_levels: bool | None = None) -> dict:
        if hard_off() and enabled:
            raise WriteError("commands are switched off on this server (BALER_WRITES=off); "
                             "they can't be turned on for a site", 403)
        if not site:
            raise WriteError("which site? (its windrowSite)")
        cur = self.site(site)
        for name, v in (("enabled", enabled), ("life_safety", life_safety), ("require_reason", require_reason),
                        ("high_levels", high_levels)):
            if v is not None and not isinstance(v, bool):
                raise WriteError(f"{name} is true or false, not {v!r}")
        for name, v in (("operator_min", operator_min), ("operator_max", operator_max)):
            if v is not None and (isinstance(v, bool) or not isinstance(v, int)):
                raise WriteError(f"{name} is a whole number, not {v!r}")
        new = {"enabled": cur["enabled"] if enabled is None else enabled,
               "life_safety": cur["life_safety"] if life_safety is None else life_safety,
               "operator_min": cur["operator_min"] if operator_min is None else operator_min,
               "operator_max": cur["operator_max"] if operator_max is None else operator_max,
               "require_reason": cur["require_reason"] if require_reason is None else require_reason,
               "high_levels": cur["high_levels"] if high_levels is None else high_levels}
        low = ADMIN_FLOOR if new["high_levels"] else WRITE_FLOOR
        # the band is checked when it is set: a band saved before the floor (or with high levels on since turned
        # off) never blocks turning commands or high levels off. allowed_levels clips it to the floor anyway.
        if (operator_min is not None or operator_max is not None) and \
                not low <= new["operator_min"] <= new["operator_max"] <= 16:
            raise WriteError(f"the operators' band must be within {low}-16, low to high"
                             + ("" if new["high_levels"] else " (levels 1-7 need high levels on for the site)"))
        with self.app.pool.connection() as conn:
            conn.execute("INSERT INTO write_sites (site, enabled, life_safety, operator_min, operator_max, changed_by, "
                         "changed_at, reason, require_reason, high_levels) VALUES (?,?,?,?,?,?,?,?,?,?) "
                         "ON CONFLICT (site) DO UPDATE SET "
                         "enabled = excluded.enabled, life_safety = excluded.life_safety, operator_min = excluded.operator_min, "
                         "operator_max = excluded.operator_max, changed_by = excluded.changed_by, "
                         "changed_at = excluded.changed_at, reason = excluded.reason, "
                         "require_reason = excluded.require_reason, high_levels = excluded.high_levels",
                         (site, int(new["enabled"]), int(new["life_safety"]), new["operator_min"], new["operator_max"],
                          by["who"], time.time(), reason, int(new["require_reason"]), int(new["high_levels"])))
        action = "enable" if new["enabled"] and not cur["enabled"] else "disable" if cur["enabled"] and not new["enabled"] \
            else "site settings"
        self.audit(by["who"], action, f"site:{site}", value=new, before={k: cur[k] for k in new}, reason=reason,
                   by=by)
        if enabled is None:
            return self.site(site)
        from baler.single import connectors

        # alarms_pending, alarms: what became of receiving controllers' alarms (connectors.commands_switched)
        return {**connectors.commands_switched(self.app, site, new["enabled"], by["who"], reason, by), **self.site(site)}

    def _guard(self, who: dict, site: str, target: str, level: int | None, value=None, confirm: bool = False,
               restoring: bool = False, relinquish: bool = False, reason: str | None = None) -> None:
        """Refuse (and audit the refusal) a command this caller may not send now."""
        def refuse(msg, status=403, **extra):
            self.audit(who["who"], "refused", target, level, value, reason=reason, ok=False, error=msg, by=who)
            exc = WriteError(msg, status, **extra)
            exc.audited = True
            raise exc
        st = self.site(site)
        if st["require_reason"] and who.get("via") == "ui" and not real_reason(reason):
            # Haystack's pointWrite has no reason field: it is recorded with its key and address instead
            refuse(f"site {site} asks for a real reason: a few words on what and why (at least 10 characters), "
                   f"not {reason!r}", 400)
        if st["hard_off"]:
            refuse("commands are switched off on this server (BALER_WRITES=off)")
        if not st["enabled"] and not restoring:
            refuse(f"commands are off for site {site}; an admin can turn them on (Command card, or POST /writes/sites)")
        if relinquish and level is not None and level < WRITE_FLOOR and who["role"] == "admin" and self._holds(target, level):
            return  # ending a hold Baler made (before the floor, or with high levels on since turned off) is safer
        if level is not None and level not in allowed_levels(who["role"], st):
            if level < WRITE_FLOOR and not st["high_levels"]:
                refuse(f"level {level} ({LEVEL_MEANING.get(level, '?')}) is below the write floor: levels 1-7 are "
                       f"refused until an admin turns high levels on for site {site} (high_levels, with a reason, "
                       "audited)" + ("; only an admin may use them" if who["role"] != "admin" else ""))
            if level in (1, 2):
                refuse(f"level {level} is {LEVEL_MEANING[level]}: refused"
                       + ("" if st["life_safety"] else f" (site {site} doesn't allow life-safety levels)")
                       + ("" if who["role"] == "admin" else "; only an admin may use it"))
            if who["role"] == "operator":
                refuse(f"level {level} ({LEVEL_MEANING.get(level, '?')}) is outside the operators' band "
                       f"{st['operator_min']}-{st['operator_max']}; ask an admin")
            refuse(f"level {level} isn't yours to command")
        if relinquish:
            return  # ending an override is never capped: it makes things safer
        admin_ok = confirm and who["role"] == "admin"
        now = time.time()
        with self.app.pool.connection() as conn:
            marks = ",".join("?" * len(COMMANDS))
            times = [r[0] for r in conn.execute(
                f"SELECT ts FROM write_audit WHERE actor = ? AND ts > ? AND action IN ({marks}) AND ok = 1 "
                f"AND value IS NOT NULL ORDER BY ts", (who["key"], now - 60, *COMMANDS))]
            points = {r[0] for r in conn.execute(f"SELECT DISTINCT target FROM write_audit WHERE actor = ? AND ts > ? "
                                                 f"AND action IN ({marks}) AND ok = 1 AND value IS NOT NULL",
                                                 (who["key"], now - REACH_WINDOW_S, *COMMANDS))}
        if len(times) >= RATE_PER_MIN and not admin_ok:
            wait = max(1, math.ceil(times[len(times) - RATE_PER_MIN] + 60 - now))
            refuse(f"{len(times)} commands in the last minute from {who['who']}: the limit is {RATE_PER_MIN} a minute; "
                   f"the next is allowed in {wait} s" + (", or confirm as an admin" if who["role"] == "admin" else "")
                   + " (relinquishing is never limited)", 429, needs_confirm=who["role"] == "admin", retry_after=wait)
        if target not in points and len(points) >= MAX_POINTS and not admin_ok:
            msg = (f"{who['who']} has commanded {len(points)} points in the last 15 minutes; "
                   f"more than {MAX_POINTS} needs an admin to confirm")
            refuse(msg, 409, needs_confirm=who["role"] == "admin")

    def note_priority(self, topic: str, priority) -> None:
        """The controller's own priority array, as Windrow reports it with a reading (Windrow#25):
        what is commanding the point now, whoever set it."""
        if not isinstance(priority, dict):
            return
        levels = priority.get("levels") if isinstance(priority.get("levels"), dict) else {}
        active = priority.get("active")
        uri = "urn:point:" + topic
        key = _j({"a": active, "l": levels})
        if self._seen_priority.get(uri) == key:
            return
        self._seen_priority[uri] = key
        now = time.time()
        with self.app.pool.connection() as conn:
            old = conn.execute("SELECT levels, since, ts FROM point_priority WHERE point_uri = ?", (uri,)).fetchone()
            was, since = (json.loads(old[0]), json.loads(old[1] or "{}")) if old else ({}, {})
            # since when each level is held: [when it was first seen held, whether it was seen empty before that]
            since = {k: (since.get(k) or [old[2], False]) if was.get(k) is not None else [now, old is not None]
                     for k, v in levels.items() if v is not None}
            conn.execute("INSERT INTO point_priority (point_uri, active, levels, ts, since) VALUES (?,?,?,?,?) ON CONFLICT "
                         "(point_uri) DO UPDATE SET active = excluded.active, levels = excluded.levels, ts = excluded.ts, "
                         "since = excluded.since", (uri, active if isinstance(active, int) else None, _j(levels), now, _j(since)))

    def controller(self, uri: str) -> dict | None:
        with self.app.pool.connection() as conn:
            row = conn.execute("SELECT active, levels, ts FROM point_priority WHERE point_uri = ?", (uri,)).fetchone()
        if row is None:
            return None
        return {"active": row[0], "levels": {int(k): v for k, v in json.loads(row[1]).items()}, "ts": row[2]}

    def _holds(self, target: str, level: int) -> bool:
        with self.app.pool.connection() as conn:
            return conn.execute("SELECT 1 FROM point_write_levels WHERE point_uri = ? AND level = ?",
                                (target, level)).fetchone() is not None

    def in_hand(self, scope) -> list[dict]:
        """What is left in hand, by site (#399): [{site, dis, reporting, points: [...]}], the longest held first.
        `reporting`: how many of the site's points say what is commanding them. At 0 an override made at the
        controller can't be seen there, which is not the same as there being none."""
        from baler.single import access

        lim = access.limited(scope)
        with self.app.pool.connection() as conn:
            own = conn.execute("SELECT point_uri, level, value, who, reason, written_at, expires_at FROM point_write_levels").fetchall()
            seen = conn.execute("SELECT point_uri, levels, since, ts FROM point_priority").fetchall()
            # a level Baler has given up since the controller last said it was held is not held
            ended = {(r[0], r[1]): r[2] for r in conn.execute(
                "SELECT target, level, max(ts) FROM write_audit WHERE ok = 1 AND value IS NULL AND action IN "
                "('relinquish', 'expire', 'pointWrite') GROUP BY target, level")}
        if lim:
            own, seen = [r for r in own if scope.allows(r[0])], [r for r in seen if scope.allows(r[0])]
        held = [{"point": u, "level": lv, "value": json.loads(v), "by": "baler", "who": who, "reason": why, "since": at,
                 "since_known": True, "expires_at": exp} for u, lv, v, who, why, at, exp in own]
        mine = {(r[0], r[1]) for r in own}
        for u, levels, since, ts in seen:
            began = json.loads(since or "{}")
            for k, v in json.loads(levels).items():
                lv = int(k) if str(k).isdigit() else 0
                if lv in IN_HAND and v is not None and (u, lv) not in mine and ended.get((u, lv), 0) < ts:
                    at, known = began.get(k) or [ts, False]
                    held.append({"point": u, "level": lv, "value": v, "by": "controller", "who": None, "reason": None,
                                 "since": at, "since_known": known, "expires_at": None})

        def read(uris):
            uris = sorted(set(uris))
            got = self.app.backend.read_ids([oh.Ref(ha.uri_to_ref(u)) for u in uris]) if uris else []
            return {u: r for u, r in zip(uris, got) if r is not None}

        def ref(rec, tag):
            return getattr((rec or {}).get(tag), "id", None)

        # ponytail: reads every point with a priority array to count them by site; keep the site beside it if that is slow
        recs = read([x["point"] for x in held] + [r[0] for r in seen])
        equips = read([ha.ref_to_uri(e) for x in held if (e := ref(recs.get(x["point"]), "equipRef"))])
        names = {s["id"]: s["dis"] for s in access.all_sites(self.app) if not lim or scope.allows_site(s["id"])}
        out = {s: {"site": s, "dis": d, "reporting": 0, "points": []} for s, d in names.items()}
        none = {"site": None, "dis": "On no site", "reporting": 0, "points": []}
        for r in seen:
            out.get(ref(recs.get(r[0]), "siteRef"), none)["reporting"] += 1
        for x in sorted(held, key=lambda x: x["since"]):
            rec = recs.get(x["point"])
            out.get(ref(rec, "siteRef"), none)["points"].append({
                **x, "point": ha.uri_to_ref(x["point"]), "dis": _dis(rec), "meaning": LEVEL_MEANING.get(x["level"]),
                "equip": _dis(equips.get(ha.ref_to_uri(e))) if (e := ref(rec, "equipRef")) else None,
                "tz": ranges.record_zone(self.app, rec)})
        return list(out.values()) + ([none] if none["points"] and not lim else [])

    def levels(self, uri: str) -> list[dict]:
        with self.app.pool.connection() as conn:
            rows = conn.execute("SELECT level, value, who, reason, written_at, expires_at FROM point_write_levels "
                                "WHERE point_uri = ? ORDER BY level", (uri,)).fetchall()
        return [{"level": lv, "value": json.loads(v), "who": who, "reason": why, "written_at": at, "expires_at": exp}
                for lv, v, who, why, at, exp in rows]

    @audited("write")
    def write(self, ref: str, value, level: int = 8, minutes: float | None = None, who: str | None = None,
              reason: str | None = None, action: str = "write", by: dict | None = None, confirm: bool = False,
              permanent: bool = False) -> dict:
        """Command one level (1-16) of a point's priority array; value None relinquishes it. `by` is
        the caller (actor()); every caller's command passes the guard rails. Without one, it is
        Baler's own (the expiry sweep). No `minutes`: DEFAULT_MINUTES, unless `permanent` (admins)."""
        value = _plain(value)
        if level == DEFAULT_LEVEL:
            raise WriteError("level 17 is the point's relinquish default, not a priority level: an admin changes it "
                             "on its own (POST /writes/default)")
        if not isinstance(level, int) or isinstance(level, bool) or not 1 <= level <= 16:
            raise WriteError(f"level is a whole number 1-16, got {level!r}")
        if value is None:
            if minutes is not None or permanent:
                raise WriteError("a relinquish takes no duration")
        elif permanent:
            if minutes is not None:
                raise WriteError("say minutes or permanent, not both")
            if by is not None and by["role"] != "admin":
                raise WriteError("only an admin may write an override that never ends", 403)
        else:
            minutes = DEFAULT_MINUTES if minutes is None else minutes
            if isinstance(minutes, bool) or not isinstance(minutes, (int, float)) or not math.isfinite(minutes) \
                    or not 0 < minutes <= MAX_MINUTES:
                raise WriteError(f"minutes is a number over 0 and at most {MAX_MINUTES} (7 days); got {minutes!r}")
        uri, rec = self.point(ref)
        if "writable" not in rec:
            raise WriteError(f"{rec.get('dis') or uri} is not writable (its controller object has no priority array)")
        er = rec.get("equipRef")
        site, inst = self._route(ha.ref_to_uri(er.id) if isinstance(er, oh.Ref) else None, rec.get("dis") or uri)
        if by is not None:
            who = by["who"]
            if value is not None:
                try:
                    value = check_value(rec, value)
                except WriteError as exc:
                    self.audit(who, "refused", uri, level, value, reason=reason, ok=False, error=str(exc), by=by)
                    exc.audited = True
                    raise
            self._guard(by, site, uri, level, value, confirm, restoring=value is None, relinquish=value is None,
                        reason=reason)
        before = {"levels": self.levels(uri), "curVal": _plain_or_none(rec.get("curVal")),
                  "controller": self.controller(uri)}
        expires_at = time.time() + float(minutes) * 60 if minutes is not None else None
        try:
            res = self.commander.point_write(site, inst, uri[len("urn:point:"):], value, level)
        except pw.CommandError as exc:
            self.audit(who, action, uri, level, value, before, expires_at, reason, ok=False, error=str(exc),
                       by=by)
            err = WriteError(str(exc), 400 if exc.invalid else 502)
            err.audited = True
            raise err from None
        with self.app.pool.connection() as conn:
            if value is None:
                conn.execute("DELETE FROM point_write_levels WHERE point_uri = ? AND level = ?", (uri, level))
            else:
                conn.execute("INSERT INTO point_write_levels (point_uri, level, value, who, reason, written_at, expires_at) "
                             "VALUES (?,?,?,?,?,?,?) ON CONFLICT (point_uri, level) DO UPDATE SET value = excluded.value, "
                             "who = excluded.who, reason = excluded.reason, written_at = excluded.written_at, "
                             "expires_at = excluded.expires_at", (uri, level, _j(value), who, reason, time.time(), expires_at))
        self.audit(who, action, uri, level, value, before, expires_at, reason, result=res, by=by)
        return {"point": uri, "level": level, "value": value, "expires_at": expires_at, "permanent": expires_at is None
                and value is not None, "present_value": (res or {}).get("present_value")}

    @audited("set default")
    def set_default(self, ref: str, value, by: dict | None, reason: str, confirm: bool = False) -> dict:
        """Change a point's relinquish default (the value when every level is empty): admins only,
        untimed, audited with the value it replaced, as the controller reported it before the write."""
        value = _plain(value)
        uri, rec = self.point(ref)
        if "writable" not in rec:
            raise WriteError(f"{rec.get('dis') or uri} is not writable (its controller object has no priority array)")
        if value is None:
            raise WriteError("a relinquish default can be changed but not emptied: give the value to use")
        er = rec.get("equipRef")
        site, inst = self._route(ha.ref_to_uri(er.id) if isinstance(er, oh.Ref) else None, rec.get("dis") or uri)
        if by is not None:
            try:
                value = check_value(rec, value)
                if by["role"] != "admin":
                    raise WriteError("only an admin may change a point's relinquish default", 403)
            except WriteError as exc:
                self.audit(by["who"], "refused", uri, DEFAULT_LEVEL, value, reason=reason, ok=False, error=str(exc),
                           by=by)
                exc.audited = True
                raise
            self._guard(by, site, uri, None, value, confirm, reason=reason)
        who = by["who"] if by else "baler"
        try:
            res = self.commander.point_write(site, inst, uri[len("urn:point:"):], value, DEFAULT_LEVEL)
        except pw.CommandError as exc:
            self.audit(who, "set default", uri, DEFAULT_LEVEL, value, None, None, reason, ok=False, error=str(exc),
                       by=by)
            err = WriteError(str(exc), 400 if exc.invalid else 502)
            err.audited = True
            raise err from None
        previous = (res or {}).get("previous_default")
        self.audit(who, "set default", uri, DEFAULT_LEVEL, value, {"default": previous}, None, reason, result=res,
                   by=by)
        return {"point": uri, "default": value, "previous": previous, "present_value": (res or {}).get("present_value")}

    def default(self, uri: str) -> dict | None:
        """The last change Baler made to a point's relinquish default: value, what it replaced, who, when."""
        with self.app.pool.connection() as conn:
            row = conn.execute("SELECT value, before, who, ts, reason FROM write_audit WHERE target = ? AND action = "
                               "'set default' AND ok = 1 ORDER BY id DESC LIMIT 1", (uri,)).fetchone()
        if row is None:
            return None
        return {"value": json.loads(row[0]), "previous": (json.loads(row[1]) or {}).get("default") if row[1] else None,
                "who": row[2], "ts": row[3], "reason": row[4]}

    # ------------------------------------------------------------ schedules
    def _equip(self, ref: str) -> tuple[str, dict]:
        if not str(ref or "").strip():  # QA regression 9: "no such equipment: " named nothing
            raise WriteError("which equipment? (equip: its @id)")
        uri = ha.ref_to_uri(ref)
        recs = self.app.backend.read_ids([oh.Ref(ha.uri_to_ref(uri))])
        if not recs or recs[0] is None or not uri.startswith("urn:equip:"):
            raise WriteError(f"no such equipment: {ref}")
        return uri, recs[0]

    def _connection(self, equip_uri: str, rec: dict) -> tuple[str, str, str]:
        site, inst = self._route(equip_uri, rec.get("dis") or equip_uri)
        prefix = equip_uri[len("urn:equip:"):]
        try:
            conns = self.commander.command(site, inst, "list_connections") or []
        except pw.CommandError as exc:
            raise WriteError(str(exc), 400 if exc.invalid else 502) from None  # 502: the site, not the request
        for c in conns if isinstance(conns, list) else []:
            if str(c.get("topic_prefix", "")).rstrip("/") == prefix.rstrip("/"):
                return site, inst, c["id"]
        raise WriteError(f"the BACnet driver {site}/{inst} has no connection for {prefix}")

    def schedules(self, ref: str, scope) -> dict:
        uri, rec = self._equip(ref)
        site, inst, cid = self._connection(uri, rec)
        try:
            got = self.commander.command(site, inst, "connection_schedules", {"id": cid}, timeout=30)
        except pw.CommandError as exc:
            raise WriteError(str(exc), 400 if exc.invalid else 502) from None  # 502: the site, not the request
        return {"equip": uri, "dis": rec.get("dis"), "tz": ranges.record_zone(self.app, rec), "site": site, "instance": inst, "connection": cid,
                **(got if isinstance(got, dict) else {}), "writes": self.schedule_writes(uri), "commands": self.described(site, scope)}

    def _read_object(self, site, inst, cid, obj) -> dict:
        got = self.commander.command(site, inst, "connection_schedules", {"id": cid}, timeout=30) or {}
        kind = "calendars" if obj.startswith("calendar") else "schedules"
        for o in got.get(kind) or []:
            if o.get("object") == obj:
                return o
        raise WriteError(f"the controller has no {obj}")

    @staticmethod
    def _fields(obj: dict, keys) -> dict:
        return {k: obj.get(k) for k in keys}

    @audited("schedule")
    def write_schedule(self, ref: str, obj: str, body: dict, minutes: float | None, who: str | None,
                       reason: str | None, by: dict | None = None, confirm: bool = False) -> dict:
        uri, rec = self._equip(ref)  # the equipment first: an unknown one isn't "nothing to write" (QA regression 9)
        if not isinstance(obj, str) or not re.fullmatch(r"schedule,\d+", obj):
            raise WriteError(f"object is the schedule's BACnet id, schedule,N; got {obj!r}")
        fields = {k: body[k] for k in ("weekly", "exceptions", "default", "effective_period") if k in body}
        if not fields:
            raise WriteError("nothing to write: send weekly, exceptions, default and/or effective_period")
        if minutes is not None and (isinstance(minutes, bool) or not isinstance(minutes, (int, float))
                                    or not math.isfinite(minutes) or not 0 < minutes <= 31 * 24 * 60):
            raise WriteError(f"minutes is a number over 0 and at most 31 days (44640); got {minutes!r}")
        check_schedule(fields)
        if by is not None:
            who = by["who"]
            self._guard(by, self._route(uri, rec.get("dis") or uri)[0], f"{uri} {obj}", None, fields, confirm,
                        reason=reason)
        site, inst, cid = self._connection(uri, rec)
        try:
            before = self._fields(self._read_object(site, inst, cid, obj), fields)
            after = self.commander.command(site, inst, "write_schedule",
                                           {"id": cid, "object": obj, **fields, "who": who, "reason": reason},
                                           timeout=30, suffix="write-schedule")
        except (pw.CommandError, WriteError) as exc:
            self.audit(who, "schedule", f"{uri} {obj}", value=fields, reason=reason, ok=False, error=str(exc),
                       by=by)
            # 400: the controller found the schedule itself wrong (Windrow says `invalid`); 502: the site or
            # device failed or didn't answer (QA writes 7: a bad schedule read as a gateway fault)
            err = WriteError(str(exc), 400 if getattr(exc, "invalid", False) else getattr(exc, "status", 502)
                             if isinstance(exc, WriteError) else 502)
            err.audited = True
            raise err from None
        held = self._fields(after if isinstance(after, dict) else {}, fields)
        revert_at = time.time() + float(minutes) * 60 if minutes is not None else None
        wid = uuid.uuid4().hex[:12]
        with self.app.pool.connection() as conn:
            conn.execute("UPDATE schedule_writes SET state = 'superseded', ended_at = ? WHERE equip_uri = ? AND object = ? "
                         "AND state = 'active'", (time.time(), uri, obj))
            conn.execute("INSERT INTO schedule_writes (id, equip_uri, site, instance, connection, object, before, after, who, "
                         "reason, written_at, revert_at, state) VALUES (?,?,?,?,?,?,?,?,?,?,?,?, 'active')",
                         (wid, uri, site, inst, cid, obj, _j(before), _j(held), who, reason, time.time(), revert_at))
        self.audit(who, "schedule", f"{uri} {obj}", value=fields, before=before, expires_at=revert_at, reason=reason,
                   result=held, by=by)
        return {"id": wid, "equip": uri, "object": obj, "before": before, "held": held, "revert_at": revert_at}

    def schedule_writes(self, equip_uri: str | None = None) -> list[dict]:
        q = ("SELECT id, equip_uri, object, before, after, who, reason, written_at, revert_at, state, ended_at, note "
             "FROM schedule_writes")
        args: tuple = ()
        if equip_uri:
            q += " WHERE equip_uri = ?"
            args = (equip_uri,)
        with self.app.pool.connection() as conn:
            rows = conn.execute(q + " ORDER BY written_at DESC LIMIT 200", args).fetchall()
        keys = ("id", "equip", "object", "before", "held", "who", "reason", "written_at", "revert_at", "state",
                "ended_at", "note")
        out = []
        for r in rows:
            d = dict(zip(keys, r))
            d["before"], d["held"] = json.loads(d["before"]), json.loads(d["held"])
            out.append(d)
        return out

    @audited("schedule revert")
    def revert_schedule(self, wid: str, who: str, why: str = "reverted", by: dict | None = None) -> dict:
        with self.app.pool.connection() as conn:
            row = conn.execute("SELECT equip_uri, site, instance, connection, object, before, after, state FROM "
                               "schedule_writes WHERE id = ?", (wid,)).fetchone()
        if row is None:
            raise WriteError("no such schedule write")
        uri, site, inst, cid, obj, before, after, state = row
        if state != "active":
            raise WriteError(f"that write is {state}, not active")
        before, after = json.loads(before), json.loads(after)
        target = f"{uri} {obj}"
        if by is not None:  # putting back is allowed while commands are off; the rate limits still count
            who = by["who"]
            self._guard(by, site, target, None, before, restoring=True)
        try:
            now = self._fields(self._read_object(site, inst, cid, obj), after)
            if now != after:  # changed on the controller since Baler wrote it: leave it, say so
                note = "the controller's schedule changed since Baler wrote it; not reverted"
                with self.app.pool.connection() as conn:
                    conn.execute("UPDATE schedule_writes SET state = 'conflict', ended_at = ?, note = ? WHERE id = ?",
                                 (time.time(), note, wid))
                self.audit(who, "schedule revert", target, value=before, before=now, reason=why, ok=False, error=note,
                           by=by)
                return {"id": wid, "state": "conflict", "note": note}
            res = self.commander.command(site, inst, "write_schedule",
                                         {"id": cid, "object": obj, **before, "who": who, "reason": why},
                                         timeout=30, suffix="write-schedule")
        except (pw.CommandError, WriteError) as exc:
            self.audit(who, "schedule revert", target, value=before, reason=why, ok=False, error=str(exc), by=by)
            err = WriteError(str(exc), 400 if getattr(exc, "invalid", False) else 502)
            err.audited = True
            raise err from None
        with self.app.pool.connection() as conn:
            conn.execute("UPDATE schedule_writes SET state = 'reverted', ended_at = ? WHERE id = ?", (time.time(), wid))
        held = self._fields(res if isinstance(res, dict) else {}, before)
        self.audit(who, "schedule revert", target, value=before, before=after, reason=why, result=held, by=by)
        return {"id": wid, "state": "reverted", "held": held}

    # ------------------------------------------------------------ expiry
    def sweep(self, now: float | None = None) -> dict:
        """Relinquish overrides whose time is up; put back schedules whose time is up.
        A site that can't be reached now is tried again next sweep."""
        now = time.time() if now is None else now
        done = {"relinquished": 0, "reverted": 0, "failed": 0}
        with self._lock:
            with self.app.pool.connection() as conn:
                due = conn.execute("SELECT point_uri, level, reason, expires_at FROM point_write_levels WHERE expires_at "
                                   "IS NOT NULL AND expires_at <= ?", (now,)).fetchall()
                sched = [r[0] for r in conn.execute("SELECT id FROM schedule_writes WHERE state = 'active' AND revert_at "
                                                    "IS NOT NULL AND revert_at <= ?", (now,)).fetchall()]
            for uri, level, reason, exp in due:
                late = now - exp
                note = f"override ended ({reason or 'no reason'})"
                if late > 2 * SWEEP_S:
                    note += f"; {_span(late)} late: Baler wasn't running, or couldn't reach the site, when it ran out"
                try:
                    self.write(ha.uri_to_ref(uri), None, level, who="expiry", reason=note, action="expire")
                    done["relinquished"] += 1
                except WriteError:
                    done["failed"] += 1
            for wid in sched:
                try:
                    self.revert_schedule(wid, "expiry", "the schedule override's time is up")
                    done["reverted"] += 1
                except WriteError:
                    done["failed"] += 1
        from baler.single import connectors

        connectors.alarms_off_again(self.app)
        return done


def _span(s: float) -> str:
    return f"{s:.0f} s" if s < 90 else f"{s / 60:.0f} min" if s < 5400 else f"{s / 3600:.1f} h"


def _dis(rec) -> str | None:
    if not rec:
        return None
    return rec.get("dis") or (rec["id"].dis if isinstance(rec.get("id"), oh.Ref) else None)


def _plain_or_none(v):
    try:
        return _plain(v)
    except WriteError:
        return str(v)


def make_commander(app):
    """A Commander on the embedded broker, as its internal client (sees every site's results);
    without one, on MQTT_HOST/MQTT_PORT like compose."""
    bridge = getattr(app, "mqtt", None)
    if bridge is None:
        return pw.Commander(signer=app.command_keys)  # signed either way (baler.command_sign)
    import paho.mqtt.client as mqtt

    from baler.single import mqtt as sm

    def factory(on_message):
        ready = threading.Event()
        c = mqtt.Client(mqtt.CallbackAPIVersion.VERSION2, client_id=f"baler-single-cmd-{uuid.uuid4().hex[:6]}")
        c.username_pw_set(*bridge.internal)
        c.on_message = on_message

        def on_connect(client, userdata, flags, rc, props):
            client.subscribe([("cmd/+/+/result", 1), ("cmd/+/+/status", 1)])

        def on_subscribe(client, userdata, mid, rcs, props):
            ready.set()
        c.on_connect, c.on_subscribe = on_connect, on_subscribe
        c._baler_loop = sm.ClientLoop(c).connect("127.0.0.1" if bridge.host in ("0.0.0.0", "") else bridge.host,
                                                 bridge.port)  # not loop_start: select() stops at descriptor 1024
        ready.wait(10)
        return c
    return pw.Commander(client_factory=factory, signer=app.command_keys)


class SingleBackend(ha.Backend):
    """Haystack pointWrite through single-node's writes (audited, SQLite), not compose's Postgres array."""

    writes: Writes | None = None
    takes_caller = True  # haystack_api passes the verified claims: the guard rails need the role

    def read_page(self, text: str, limit: int | None, scope=ha.EVERYTHING, after: str | None = None):
        """A site-limited caller's filter read, with curStatus/curErr as point_status lays them over the records
        (integrator A9), like everyone else's. The shared read takes the SPARQL path for a scoped caller (so a
        path hop can't test another site's tags) and builds records with curStatus "ok" on any point with
        history: a dead point would match curStatus=="ok" and read "ok" for them only."""
        idx = getattr(self, "records", None)
        overlay = getattr(idx, "overlay", None)
        if overlay is None or scope is ha.EVERYTHING or not scope.sparql("s"):
            return super().read_page(text, limit, scope, after)
        from baler import hisquery
        from baler.single.records import _LIVE_STATUS

        try:
            node = ha._decode_refs(hisquery.parse_query(text).filter)
        except hisquery.HisQueryError:
            return super().read_page(text, limit, scope, after)  # it says what is wrong with the filter
        if not _LIVE_STATUS.search(repr(node)):
            recs, cursor = super().read_page(text, limit, scope, after)
            by = {ha.ref_to_uri(r["id"].id): r for r in recs if isinstance(r.get("id"), oh.Ref)}
            shown = overlay.apply(by)
            return [shown.get(ha.ref_to_uri(r["id"].id), r) if isinstance(r.get("id"), oh.Ref) else r
                    for r in recs], cursor
        if "Path(" in repr(node):
            raise ha.OpError("a filter on curStatus or curErr with a -> path can't be read by a site-limited account: "
                             "read it without the path (for example equipRef==@id and curStatus==\"stale\")")
        uris = idx.match(node)
        if uris is None:
            return super().read_page(text, limit, scope, after)
        import bisect

        uris = hisquery.visible_uris(self.store, uris, scope)  # the scope's own rule, as reads by id
        if after is not None:
            uris = uris[bisect.bisect_right(uris, after):]
        page = uris if limit is None else uris[:limit]
        recs = idx.get(page)
        more = limit is not None and len(uris) > limit
        return [recs[u] for u in page if u in recs], (page[-1] if more and page else None)

    def point_write(self, ref, level, val, who, user_sub, scope=ha.EVERYTHING, duration_s=None, caller=None):
        if duration_s is not None and level != 8:
            raise ha.OpError("duration only applies to level 8")
        self._writable_point(ref, scope)  # scope and existence as the Haystack API checks them
        by = actor(self.writes.app, caller) or {"who": who, "key": f"user:{user_sub}", "role": None}
        label = f" (who: {who})" if who and who != by["who"] else ""
        try:
            if level == DEFAULT_LEVEL:  # Haystack's "default" level: the relinquish default
                self.writes.set_default(ref.id, val, by, reason="Haystack pointWrite" + label)
                return
            # no duration: Baler's default expiry, at every level (Haystack would hold it forever)
            self.writes.write(ref.id, val, level, None if duration_s is None else duration_s / 60,
                              reason="Haystack pointWrite" + label, action="pointWrite", by=by)
        except WriteError as exc:
            raise ha.OpError(str(exc)) from None

    def point_write_refused(self, ref, level, val, why: str, caller=None) -> None:
        """A pointWrite refused for its shape (no level, no val column, a bad level), before the
        point was looked at: one audit row, like every other refused attempt (QA writes 6, R3)."""
        by = actor(self.writes.app, caller) or {"who": "not signed in", "key": None, "role": None, "via": "haystack"}
        lv = level.val if isinstance(level, oh.Number) and level.val == int(level.val) else None
        try:
            value = _plain(val)
        except WriteError:
            value = repr(val)
        self.writes.audit(by["who"], "refused", ha.ref_to_uri(ref.id) if ref is not None else "pointWrite",
                          int(lv) if lv is not None else None, value, reason="Haystack pointWrite", ok=False,
                          error=why, by=by)

    def point_write_array(self, ref, scope=ha.EVERYTHING):
        """Baler's levels, and the levels the controller reports that Baler doesn't hold (acceptance: the API showed
        nothing at level 10 while the Command card said the controller held it). Those say who: "the controller:
        not Baler", and how old the report is (reported, seconds)."""
        uri, _ = self._writable_point(ref, scope)
        held = {r["level"]: r for r in self.writes.levels(uri)}
        ctl = self.writes.controller(uri) or {}
        theirs = ctl.get("levels") or {}
        now = time.time()

        def val(v):
            return oh.Number(float(v)) if isinstance(v, (int, float)) and not isinstance(v, bool) else v
        rows = []
        for lv in pw.LEVELS:
            row = {"level": oh.Number(lv), "levelDis": pw.LEVEL_DIS.get(lv, str(lv))}
            r = held.get(lv)
            if r:
                row["val"], row["valDis"], row["who"] = val(r["value"]), str(r["value"]), r["who"]
                if r["expires_at"] is not None:
                    row["expires"] = oh.Number(max(0.0, r["expires_at"] - now), "s")
            elif lv in theirs and theirs[lv] is not None:
                row["val"], row["valDis"] = val(theirs[lv]), str(theirs[lv])
                row["who"] = "the controller: not Baler"
                row["reported"] = oh.Number(round(max(0.0, now - ctl["ts"])), "s")
            rows.append(row)
        return oh.Grid.from_rows(rows, cols=["level", "levelDis", "val", "valDis", "who", "expires", "reported"])

    def expire_overrides(self) -> int:
        return self.writes.sweep()["relinquished"]


# ------------------------------------------------------------------ routes

def start(app) -> None:
    def loop():  # the first sweep at once: overrides that ran out while Baler was down end now
        while True:
            try:
                app.writes.sweep()
            except Exception as exc:  # noqa: BLE001
                print(f"writes: {exc}", flush=True)
            if app._stop.wait(SWEEP_S):
                return
    threading.Thread(target=write_guard.machine_target("engine", loop), name="writes", daemon=True).start()


def _sent(handler) -> dict:
    """A refused write's body, read for the audit (QA regression 6: a viewer's refusal named no point, value or
    reason): point, value, level and reason from a JSON object, or the first row of a Haystack grid. Reading it
    also leaves a kept-alive connection clean. Anything unreadable is simply not recorded."""
    from baler.single.app import body_length

    try:
        raw = handler.rfile.read(body_length(handler) or 0)
    except Exception:  # noqa: BLE001 - a body too large or malformed: the refusal stands without it
        return {}
    text_ = raw.decode("utf-8", "replace").strip()
    if not text_:
        return {}
    if urlsplit(handler.path).path.startswith("/api/"):
        import openhay as oh

        try:
            g = oh.decode_grid(text_, None if text_.startswith("{") else "zinc")
            row = next(iter(g.rows), None)
        except Exception:  # noqa: BLE001 - not a grid
            return {}
        if row is None:
            return {}
        rid, val, lvl = row.get("id"), row.get("val"), row.get("level")
        return {"point": "@" + rid.id if isinstance(rid, oh.Ref) else None,
                "value": val.val if isinstance(val, oh.Number) else val if isinstance(val, (str, bool)) else None,
                "level": int(lvl.val) if isinstance(lvl, oh.Number) and float(lvl.val).is_integer() else None}
    try:
        req = json.loads(text_)
    except ValueError:
        return {}
    if not isinstance(req, dict):
        return {}
    pt = req.get("point", req.get("equip", req.get("site")))
    return {"point": pt if isinstance(pt, str) else None, "value": req.get("value"),
            "level": req.get("level") if isinstance(req.get("level"), int) and not isinstance(req.get("level"), bool)
            else None, "reason": req.get("reason") if isinstance(req.get("reason"), str) else None}


def refused_at_the_door(app, handler, target: str, role: str) -> None:
    """A write the role check stopped (not signed in, a viewer, an operator on an admin's route):
    in the audit too, with who it was if anyone and where from (QA writes 6). Not counted against
    the rate limits: nothing was commanded. Kept to the newest REFUSED_KEEP of these."""
    from baler.single.accounts import client_ip
    from baler.single.app import caller
    from baler.single.edit import _who

    claims = caller(handler, app)
    who = _who(app, claims) if claims else "not signed in"
    why = "not signed in" if claims is None else f"a {claims.get('role')} may not; needs {role}"
    via = "haystack" if urlsplit(handler.path).path.startswith("/api/") else "ui"
    sent = _sent(handler)
    if sent.get("point"):  # the point they named, so a search by point finds it; the route goes in the error
        why = f"{why} ({target})"
        target = _target(sent["point"]) if not target.endswith("/writes/sites") else f"site:{sent['point']}"
    app.writes.audit(who, "refused", target, sent.get("level"), value=sent.get("value"), reason=sent.get("reason"),
                     ok=False, error=why, by={"key": None, "ip": client_ip(handler), "via": via})
    with app.pool.connection() as conn:
        conn.execute("DELETE FROM write_audit WHERE action = 'refused' AND actor IS NULL AND id < "
                     "(SELECT COALESCE(MIN(id), 0) FROM (SELECT id FROM write_audit WHERE action = 'refused' "
                     "AND actor IS NULL ORDER BY id DESC LIMIT ?))", (REFUSED_KEEP,))


REFUSED_KEEP = 20_000


def _whole(v, name: str, default=None):
    """A field that must be a whole number: 8, not 8.5, "8" or true (QA writes 7)."""
    if v is None:
        return default
    if isinstance(v, bool) or not isinstance(v, int):
        raise WriteError(f"{name} is a whole number, not {json.dumps(v)}")
    return v


def _level_sent(req: dict):
    v = req.get("level")
    return v if isinstance(v, int) and not isinstance(v, bool) else None


def _minutes(v):
    if v in (None, ""):
        return None
    if isinstance(v, bool) or not isinstance(v, (int, float)):
        raise WriteError(f"minutes is a number of minutes, not {json.dumps(v)}")
    return v


def register(app) -> None:
    from baler.single.app import json_body, require, send_json, text
    from baler.single.edit import _who

    def gate(h, role: str, target: str):
        claims = require(h, app, role)
        if not claims:
            refused_at_the_door(app, h, target, role)
        return claims

    from baler.single import access

    def mine(claims, ref, what: str) -> None:
        """A point or equip outside a site-limited caller's sites is refused exactly as one that doesn't exist."""
        sc = access.scope(app, claims)
        if access.limited(sc) and isinstance(ref, str) and ref.strip() and not sc.allows(access.to_uri(ref)):
            raise WriteError(f"no such {what}: {ref}")

    with app.pool.connection() as conn:
        conn.sql.executescript(SCHEMA)
        cols = {r[1] for r in conn.execute("PRAGMA table_info(write_audit)").fetchall()}
        for col in ("actor", "ip", "via"):  # added after the table: actor with the rate limits, ip/via with QA 6
            if col not in cols:
                conn.execute(f"ALTER TABLE write_audit ADD COLUMN {col} TEXT")
        have = {r[1] for r in conn.execute("PRAGMA table_info(write_sites)").fetchall()}
        if "require_reason" not in have:
            conn.execute("ALTER TABLE write_sites ADD COLUMN require_reason INTEGER NOT NULL DEFAULT 0")
        if "high_levels" not in have:  # the write floor: an existing site starts with levels 1-7 refused
            conn.execute("ALTER TABLE write_sites ADD COLUMN high_levels INTEGER NOT NULL DEFAULT 0")
        if "since" not in {r[1] for r in conn.execute("PRAGMA table_info(point_priority)").fetchall()}:  # with #399
            conn.execute("ALTER TABLE point_priority ADD COLUMN since TEXT")
        conn.execute("CREATE INDEX IF NOT EXISTS write_audit_actor ON write_audit (actor, ts)")
        # level 17 was kept with the overrides before it became its own action: a relinquish
        # default isn't an override (nothing ends it), so it leaves the list, with a note
        for uri, v, who in conn.execute("SELECT point_uri, value, who FROM point_write_levels WHERE level = 17").fetchall():
            conn.execute("INSERT INTO write_audit (ts, who, action, target, level, value, reason, ok, actor) "
                         "VALUES (?,?,?,?,?,?,?,1,?)", (time.time(), "baler", "note", uri, 17, v,
                         (f"level 17 = {v} (set by {who}) is the point's relinquish default, not an override: "
                          "taken off the active list; the controller keeps it until an admin changes it"), None))
        conn.execute("DELETE FROM point_write_levels WHERE level = 17")
    app.writes = Writes(app)
    if isinstance(app.backend, SingleBackend):
        app.backend.writes = app.writes

    def arg(query, k):
        return (query.get(k) or [None])[0]

    def fail(h, exc):
        if isinstance(exc, WriteError):
            wait = exc.extra.get("retry_after")
            send_json(h, exc.status, {"error": str(exc), **exc.extra}, {"Retry-After": str(wait)} if wait else None)
        else:
            send_json(h, 400, {"error": str(exc)})

    @app.route("POST", "/writes")
    def post_write(h, app, path, query, body):
        """{point, value, level=8, minutes?, permanent?, reason} writes; {point, action: "relinquish", level,
        reason} relinquishes. A missing value is refused, not read as a relinquish: a client that drops the
        field must not release an override (QA writes 7)."""
        claims = gate(h, "operator", "route:POST /writes")
        if not claims:
            return
        by = actor(app, claims, h)
        req = json_body(h)
        point = req.get("point")
        try:
            if not isinstance(point, str) or not point:
                raise WriteError("which point? (point: its @id)")
            reason = text(req, "reason")
            if not reason:
                raise WriteError("say why (reason): it goes in the audit with the write")
            act = req.get("action", "write")
            if act not in ("write", "relinquish"):
                raise WriteError(f"action is write or relinquish, not {json.dumps(act)}")
            level = _whole(req.get("level"), "level", 8)
            if act == "relinquish":
                if req.get("value") is not None:
                    raise WriteError("a relinquish takes no value")
                value = None
            else:
                if "value" not in req:
                    raise WriteError("no value: send the value to write, or action: relinquish to end this level")
                if req["value"] is None:
                    raise WriteError("value is null: to end this level send action: relinquish")
                value = req["value"]
            mine(claims, point, "point")
            out = app.writes.write(point, value, level, _minutes(req.get("minutes")), reason=reason,
                                   action=act, by=by, confirm=req.get("confirm") is True,
                                   permanent=req.get("permanent") is True)
        except WriteError as exc:
            if not exc.audited:
                app.writes.audit(by["who"], "refused", _target(point), _level_sent(req), value=req.get("value"),
                                 reason=req.get("reason") if isinstance(req.get("reason"), str) else None, ok=False,
                                 error=f"write: {exc}", by=by)
            fail(h, exc)
            return
        send_json(h, 200, out)

    @app.route("POST", "/writes/default")
    def post_default(h, app, path, query, body):
        claims = gate(h, "admin", "route:POST /writes/default")
        if not claims:
            return
        req = json_body(h)
        try:
            reason = text(req, "reason")
            if not reason:
                raise WriteError("say why (reason): it goes in the audit with the change")
            for k in ("minutes", "level", "permanent"):  # QA regression 5: not silently ignored
                if req.get(k) is not None:
                    raise WriteError(f"a relinquish default has no {k}: it is the value when every level is empty, "
                                     "and holds until it is changed again")
            send_json(h, 200, app.writes.set_default(str(req.get("point") or ""), req.get("value"),
                                                     by=actor(app, claims, h), reason=reason,
                                                     confirm=req.get("confirm") is True))
        except WriteError as exc:
            if not exc.audited:
                by = actor(app, claims, h)
                app.writes.audit(by["who"], "refused", _target(req.get("point")), None, value=req.get("value"),
                                 reason=req.get("reason") if isinstance(req.get("reason"), str) else None, ok=False,
                                 error=f"set default: {exc}", by=by)
            fail(h, exc)

    @app.route("POST", "/writes/sites")
    def post_sites(h, app, path, query, body):
        claims = gate(h, "admin", "route:POST /writes/sites")
        if not claims:
            return
        req = json_body(h)
        by = actor(app, claims, h)
        try:
            reason = text(req, "reason")
            if not reason:
                raise WriteError("say why (reason): a site's command settings go in the audit")
            send_json(h, 200, app.writes.set_site(str(req.get("site") or ""), by=by, reason=reason,
                                                  enabled=req.get("enabled"), life_safety=req.get("life_safety"),
                                                  operator_min=req.get("operator_min"),
                                                  operator_max=req.get("operator_max"),
                                                  require_reason=req.get("require_reason"),
                                                  high_levels=req.get("high_levels")))
        except WriteError as exc:
            if not exc.audited:
                app.writes.audit(by["who"], "refused", f"site:{req.get('site')}", ok=False,
                                 error=f"site settings: {exc}", by=by)
            fail(h, exc)

    @app.route("GET", "/writes/keys")
    def command_keys(h, app, path, query, body):
        """Admin: the keys Baler signs Windrow commands with (baler.single.command_keys), without the keys."""
        if require(h, app, "admin"):
            send_json(h, 200, app.command_keys.list())

    @app.route("POST", "/writes/keys")
    @app.route("POST", "/writes/keys/revoke")
    def change_command_key(h, app, path, query, body):
        """Admin. POST /writes/keys {site, instance}: a new key for that Windrow instance, shown in this answer
        only (the old one stops at once). POST /writes/keys/revoke {site, instance}: none; Baler then sends that
        instance nothing."""
        from baler.single.app import _audit

        claims = require(h, app, "admin")
        if not claims:
            return
        req = json_body(h)
        req = req if isinstance(req, dict) else {}
        by = actor(app, claims, h)["who"]
        try:
            if path.endswith("/revoke"):
                n = app.command_keys.revoke(req.get("site"), req.get("instance"), by)
                _audit(h, app, claims, "command key revoked", f"{req.get('site')}/{req.get('instance')}",
                       None, {"revoked": n})
                send_json(h, 200, {"ok": True, "revoked": n})
                return
            key = app.command_keys.issue(req.get("site"), req.get("instance"), by)
        except ValueError as exc:
            send_json(h, 400, {"error": str(exc)})
            return
        kid = key.partition(".")[0]
        _audit(h, app, claims, "command key issued", f"{req.get('site')}/{req.get('instance')}", None, {"kid": kid})
        send_json(h, 201, {"site": str(req["site"]).strip(), "instance": str(req["instance"]).strip(), "kid": kid,
                           "key": key, "env": "WINDROW_COMMAND_KEY"})

    @app.route("GET", "/writes/in-hand")
    def get_in_hand(h, app, path, query, body):
        claims = require(h, app, "viewer")
        if claims:
            send_json(h, 200, app.writes.in_hand(access.scope(app, claims)))

    @app.route("GET", "/writes/", "/writes/(sites|active|audit)")
    @app.route("GET", "/writes")
    def get_writes(h, app, path, query, body):
        claims = require(h, app, "viewer")
        if not claims:
            return
        sub = path[len("/writes"):].strip("/")
        sc = access.scope(app, claims)
        lim = access.limited(sc)
        if sub == "sites":
            got = app.writes.sites()
            if lim:  # the Windrow sites of the caller's equipment
                names = {r.get("windrowSite") for r in app.backend.read_filter("equip and windrowSite", None, sc)}
                got = [x for x in got if x["site"] in names]
            send_json(h, 200, [app.writes.described(x["site"], sc) for x in got])
            return
        if sub == "active":
            with app.pool.connection() as conn:
                rows = conn.execute("SELECT point_uri, level, value, who, reason, written_at, expires_at FROM "
                                    "point_write_levels ORDER BY expires_at IS NULL, expires_at, written_at").fetchall()
            if lim:
                rows = [r for r in rows if sc.allows(r[0])]
            recs = {}
            uris = sorted({r[0] for r in rows})
            if uris:
                recs = {ha.ref_to_uri(r["id"].id): r for r in app.backend.read_ids([oh.Ref(ha.uri_to_ref(u)) for u in uris])
                        if r is not None}
            now = time.time()
            # each row's times are on its site's clock (#607): each site's zone, read once
            site_of = {u: getattr((recs.get(u) or {}).get("siteRef"), "id", None) for u in uris}
            one = {s: u for u, s in site_of.items()}
            zones = {s: ranges.record_zone(app, recs.get(u)) for s, u in one.items()}
            send_json(h, 200, [{"point": ha.uri_to_ref(u), "dis": _dis(recs.get(u)), "level": lv, "tz": zones[site_of[u]],
                                "value": json.loads(v), "who": who, "reason": why, "written_at": at, "expires_at": exp,
                                "overdue": exp is not None and exp < now - 2 * SWEEP_S}
                               for u, lv, v, who, why, at, exp in rows])
            return
        if sub == "audit":
            point = arg(query, "point")
            raw = arg(query, "limit") or "100"
            if not raw.isdigit() or int(raw) < 1:
                send_json(h, 400, {"error": f"limit is a whole number above zero, not {raw!r}"})
                return
            limit = min(int(raw), 1000)
            q, args = (("SELECT ts, who, action, target, level, value, before, expires_at, reason, ok, error, result, "
                       "ip, via FROM write_audit"), ())
            if point:
                q, args = q + " WHERE (target = ? OR target LIKE ?)", (ha.ref_to_uri(point), ha.ref_to_uri(point) + " %")
            via = arg(query, "via")
            if via:  # via=mute: the mutes of fault periods, kept beside the writes (mutes.py); via=write: all but those
                q, args = q + (" AND" if args else " WHERE") + (" via IS NOT ?" if via == "write" else " via = ?"), \
                    (*args, "mute" if via == "write" else via)
            conn_site = arg(query, "site")
            if conn_site:  # when a connector's command switch and settings changed, by whom and why
                q, args = q + (" AND" if args else " WHERE") + (" target = ? AND action IN ('enable', 'disable', 'site settings')"), \
                    (*args, f"site:{conn_site}")  # what changed it: refusals, anyone's to cause, don't push those out
            with app.pool.connection() as conn:
                rows = conn.execute(q + " ORDER BY id DESC" + ("" if lim else " LIMIT ?"),
                                    args if lim else (*args, limit)).fetchall()
            if lim:  # a row is the caller's when what it targets is (a point, an equip; never a site's settings)
                rows = [r for r in rows if sc.allows(str(r[3] or "").split(" ", 1)[0])][:limit]
            keys = ("ts", "who", "action", "target", "level", "value", "before", "expires_at", "reason", "ok", "error", "result",
                    "ip", "via")
            out = []
            names = {}  # rows written before keys were named in the audit hold the key's id: shown by its name
            for r in rows:
                d = dict(zip(keys, r))
                w = d["who"]
                if isinstance(w, str) and re.fullmatch(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}", w):
                    if w not in names:
                        names[w] = app.accounts.api_key_label(w) or w
                    d["who"] = names[w]
                for k in ("value", "before", "result"):
                    d[k] = None if d[k] is None else json.loads(d[k])
                d["ok"] = bool(d["ok"])
                out.append(d)
            # what each row is about, by name: a point or equipment, or the sites a switch reaches
            uris = sorted({t.split(" ", 1)[0] for d in out if (t := str(d["target"] or "")).startswith("urn:")})
            recs = app.backend.read_ids([oh.Ref(ha.uri_to_ref(u)) for u in uris]) if uris else []
            of = {u: _dis(r) for u, r in zip(uris, recs)}
            # and in whose zone: its site's (#607), read once a site
            site_of = {u: getattr((r or {}).get("siteRef"), "id", None) for u, r in zip(uris, recs)}
            zones = {s: ranges.record_zone(app, r) for s, r in {site_of[u]: r for u, r in zip(uris, recs)}.items()}
            tz = {u: zones[s] for u, s in site_of.items()}
            for t in {str(d["target"]) for d in out if str(d["target"] or "").startswith("site:")}:
                serves = app.writes.described(t[5:], sc)["serves"]
                of[t] = ", ".join(x["dis"] for x in serves) or None
                tz[t] = serves[0]["tz"] if len({x["tz"] for x in serves}) == 1 else None  # None: the reader's own
            for d in out:
                about = str(d["target"] or "").split(" ", 1)[0]
                d["dis"], d["tz"] = of.get(d["target"]) or of.get(about), tz.get(d["target"]) or tz.get(about)
            send_json(h, 200, out)
            return
        point = arg(query, "point")
        if not point:
            send_json(h, 400, {"error": "point is required"})
            return
        try:
            mine(claims, point, "point")
            uri, rec = app.writes.point(point)
        except WriteError as exc:
            send_json(h, 404, {"error": str(exc)})
            return
        route, site = None, None
        try:
            er = rec.get("equipRef")
            route = dict(zip(("site", "instance"), app.writes._route(ha.ref_to_uri(er.id) if isinstance(er, oh.Ref) else None, uri)))
            site = app.writes.described(route["site"], sc)
        except WriteError as exc:
            route = {"error": str(exc)}
        now = time.time()
        levels = [{**lv, "overdue": lv["expires_at"] is not None and lv["expires_at"] < now - 2 * SWEEP_S}
                  for lv in app.writes.levels(uri)]
        states = [x.strip() for x in rec["enum"].split(",")] if isinstance(rec.get("enum"), str) else None
        send_json(h, 200, {"point": ha.uri_to_ref(uri), "writable": "writable" in rec, "levels": levels,
                           "tz": ranges.record_zone(app, rec),
                           "route": route, "site": site, "curVal": _plain_or_none(rec.get("curVal")),
                           "allowed_levels": allowed_levels(claims.get("role"), site) if site and site["enabled"] else [],
                           "meanings": LEVEL_MEANING, "controller": app.writes.controller(uri),
                           "limits": {"kind": rec.get("kind"), "min": _num(rec.get("minVal")), "max": _num(rec.get("maxVal")),
                                      "unit": rec.get("unit"), "states": states},
                           "rate": {"per_minute": RATE_PER_MIN, "points_per_15_min": MAX_POINTS},
                           "default_minutes": DEFAULT_MINUTES, "default": app.writes.default(uri),
                           "can_set_default": claims.get("role") == "admin" and bool(site and site["enabled"])})

    @app.route("GET", "/schedules/", "/schedules/writes")
    @app.route("GET", "/schedules")
    def get_schedules(h, app, path, query, body):
        claims = require(h, app, "viewer")
        if not claims:
            return
        sc = access.scope(app, claims)
        if path.rstrip("/") == "/schedules/writes":
            eq = arg(query, "equip")
            rows = app.writes.schedule_writes(ha.ref_to_uri(eq) if eq else None)
            send_json(h, 200, [r for r in rows if not access.limited(sc) or sc.allows(r.get("equip"))])
            return
        try:
            mine(claims, arg(query, "equip") or "", "equipment")
            send_json(h, 200, app.writes.schedules(arg(query, "equip") or "", sc))
        except WriteError as exc:
            fail(h, exc)

    @app.route("POST", "/schedules/", "/schedules/revert")
    @app.route("POST", "/schedules")
    def post_schedules(h, app, path, query, body):
        claims = gate(h, "operator", f"route:POST {path.rstrip('/')}")
        if not claims:
            return
        req = json_body(h)
        who = _who(app, claims)
        by = actor(app, claims, h)
        try:
            if path.rstrip("/") == "/schedules/revert":
                sc = access.scope(app, claims)
                if access.limited(sc):
                    with app.pool.connection() as conn:
                        row = conn.execute("SELECT equip_uri FROM schedule_writes WHERE id = ?",
                                           (str(req.get("id") or ""),)).fetchone()
                    if row is None or not sc.allows(row[0]):
                        raise WriteError("no such schedule write")
                send_json(h, 200, app.writes.revert_schedule(str(req.get("id") or ""), who,
                                                             text(req, "reason") or "reverted by hand", by=by))
                return
            reason = text(req, "reason")
            if not reason:
                raise WriteError("say why (reason): it goes in the audit with the write")
            mine(claims, str(req.get("equip") or ""), "equipment")
            send_json(h, 200, app.writes.write_schedule(str(req.get("equip") or ""), req.get("object"), req,
                                                         _minutes(req.get("minutes")), who, reason,
                                                         by=by, confirm=req.get("confirm") is True))
        except WriteError as exc:
            if not exc.audited:
                app.writes.audit(who, "refused", _target(req.get("equip")), ok=False, error=f"schedule: {exc}", by=by)
            fail(h, exc)


__all__ = ["SingleBackend", "WriteError", "Writes", "make_commander", "register", "start"]
