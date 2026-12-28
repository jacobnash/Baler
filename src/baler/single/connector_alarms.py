"""Connector-down alarms: a connector that stops bringing data in opens an alarm in the same list as the rules'
(acceptance A9: the integrator saw "Sensor not reporting" per point, and nothing saying the connection was down).

Each check, every rules pass (App.rules_loop):

    a field connection (oBIX, OPC UA, SNMP, SQL...)   enabled, and its polls have failed for GRACE_S and two runs;
                                                      or it answers but has brought no new reading for three runs
    a Haystack source                                 enabled, and its last pull failed, or it is behind
    BACnet/Modbus (Windrow)                           turned on, and the process hasn't answered for GRACE_S,
                                                      or can't start for a cause the server knows (it rejects
                                                      its start arguments: at once, connectors.fault_text);
                                                      a device it reads that has been in error for GRACE_S
                                                      (critical), or with some of its points failing (warning)

An alarm is on the connection (urn:baler:connector/<kind>/<id>: only callers who see every site see it, as only
they see the connections) or, for a Windrow device, on the equip it made for the device, so it names the
building like any other alarm and a site-limited user sees their own. It clears when the check passes, or when
the connector is turned off or deleted (turned off is a choice, not a fault). Its message says since when and
the connector's last error, and follows the state while it is open. Connector alarms are not equipment faults:
the fault history (faults.history) and its costs leave them out.
"""

from __future__ import annotations

import json
import time
import weakref
from datetime import datetime, timezone

RULE_PREFIX = "connector:"
CONNECTOR_WHY = "when the connection was found down"  # its start (fault_dates.CONNECTOR, #475)
GRACE_S = 300  # a blip (one lost poll, a restart) is not an outage
_SINCE: weakref.WeakKeyDictionary = weakref.WeakKeyDictionary()  # app -> {key: first seen down}, Windrow's process


def _when(ts: float | None) -> str:
    return datetime.fromtimestamp(ts, timezone.utc).strftime("%Y-%m-%d %H:%M UTC") if ts else "never"


def _every(schedule: str) -> int:
    from baler.single import jobs

    try:
        kind, n = jobs.parse_schedule(schedule)
    except ValueError:
        return 900
    return n if kind == "every" else 86400


def _field(app, now: float) -> dict:
    from baler.single import fieldconn

    out = {}
    for c in fieldconn.connections(app):
        if not c["enabled"]:
            continue
        key = (RULE_PREFIX + "field", f"urn:baler:connector/{c['kind']}/{c['id']}")
        every = _every(c["schedule"])
        label = f"Connection {c['name']} ({c['kind']})"
        good = c["last_ok"] or c.get("changed_at") or 0
        if c["health"] == "failing" and now - good >= max(GRACE_S, 2 * every):
            out[key] = ("critical", (f"{label} down: no good poll since {_when(c['last_ok'])}; "
                                    f"last error: {str(c['last_error'] or '')[:300]}"))
        elif c["health"] == "ok" and c["lag_s"] is not None and c["lag_s"] >= max(3 * every, 900) + GRACE_S:
            out[key] = ("warning", f"{label} answers but has brought no new reading since {_when(c['newest_ts'])}")
    return out


def _sources(app, now: float) -> dict:
    from baler.single import sources

    out = {}
    for s in sources.sources(app):
        if not s["enabled"]:
            continue
        key = (RULE_PREFIX + "haystack", f"urn:baler:connector/haystack/{s['id']}")
        label = f"Haystack source {s['name']}"
        if s["state"] == "failing":
            out[key] = ("critical", (f"{label} down: its last pull failed ({_when(s.get('last_start'))}): "
                                    f"{str(s.get('last_error') or '')[:300]}"))
        elif s["state"] == "behind":
            out[key] = ("warning", f"{label} behind: history complete only to {_when(s.get('complete_to'))}")
    return out


def _windrow(app, now: float) -> dict | tuple[dict, bool]:
    from baler import ingest
    from baler.single import connectors

    w = getattr(app, "windrow", None)
    since = _SINCE.setdefault(app, {})
    if w is None or not w.settings().get("enabled"):
        since.clear()
        return {}
    key = (RULE_PREFIX + "bacnet", "urn:baler:connector/windrow/process")
    if not connectors.installed() or not w.answering():
        # its devices can't be judged while it doesn't answer: their open alarms stay as they are (held); a list
        # read that failed before it went away starts its grace again once it answers (a restart is no outage)
        since.pop("devices", None)
        first = since.setdefault("process", now)
        fault = w.current() if connectors.installed() else None
        if fault:  # it can't start, and the server knows why: not a blip, and not merely "not answering"
            return {key: ("critical", (f"BACnet/Modbus connector can't start: {connectors.fault_text(fault)} "
                                       f"Since {_when(fault['since'])}."))}, True
        if now - first < GRACE_S:
            return {}, True
        why = "it isn't installed" if not connectors.installed() else \
            f"last exit {w.last_exit['code']} at {_when(w.last_exit['at'])}, {w.restarts} restarts" if w.last_exit \
            else "it hasn't started"
        return {key: ("critical", f"BACnet/Modbus connector (Windrow) not answering since {_when(first)}: {why}")}, True
    since.pop("process", None)
    status, data, _ = w.call("GET", "connections", timeout=10)
    try:
        conns = json.loads(data) if status < 400 else None
    except ValueError:
        conns = None
    if conns is None:  # one failed call is not every device back: hold what is open, and past the grace say so
        first = since.setdefault("devices", now)
        if now - first < GRACE_S:
            return {}, True
        why = f"HTTP {status}" if status >= 400 else "its answer isn't JSON"
        return {key: ("warning", (f"BACnet/Modbus connector (Windrow) answers, but its device list can't be read "
                                 f"since {_when(first)} ({why}): its devices' alarms are held as they were"))}, True
    since.pop("devices", None)
    conns = conns.get("connections", conns) if isinstance(conns, dict) else conns
    out = {}
    for c in conns if isinstance(conns, list) else []:
        ps = c.get("poll_status") or {}
        prefix = str(c.get("topic_prefix") or "")
        if not prefix or ps.get("state") not in ("error", "partial"):
            continue
        last = ps.get("last_value_at") or ps.get("first_error_at") or ps.get("last_error_at")
        if ps["state"] == "error" and last and now - float(last) < GRACE_S:
            continue
        uri = str(ingest.topic_prefix_to_equip_uri(prefix))  # the equip ingest made for the device
        dev = f"BACnet device {c.get('device_instance')} at {c.get('device_address')}"
        err = str(ps.get("last_error") or "")[:300]
        if ps["state"] == "error":
            out[(RULE_PREFIX + "bacnet", uri)] = ("critical", (f"{dev} not answering: no reading since "
                                                              f"{_when(float(last) if last else None)}; last error: {err}"))
        else:
            out[(RULE_PREFIX + "bacnet", uri)] = ("warning", (f"{dev}: {ps.get('failing_count') or 'some'} of "
                                                             f"{len(c.get('points') or [])} points failing; last error: {err}"))
    return out


CHECKS = (("field", "_field"), ("haystack", "_sources"), ("bacnet", "_windrow"))


def judged(app, now: float | None = None) -> tuple[dict, set[str]]:
    """({(rule_id, uri): (severity, message)} for every connector down now, the rule ids whose check couldn't
    judge this pass). A check that can't run, or can't see its devices (Windrow not answering, one failed call),
    says so and holds: its open alarms neither clear nor reopen, so a hiccup never reads as "back" and then as a
    new outage. The other checks still run."""
    now = now or time.time()
    out, held = {}, set()
    for kind, name in CHECKS:
        try:
            got = globals()[name](app, now)
        except Exception as exc:  # noqa: BLE001 - one connector type's trouble never hides another's
            print(f"connector alarms: {name}: {exc}", flush=True)
            held.add(RULE_PREFIX + kind)
            continue
        if isinstance(got, tuple):
            got, hold = got
            if hold:
                held.add(RULE_PREFIX + kind)
        out.update(got)
    return out, held


def down(app, now: float | None = None) -> dict:
    """{(rule_id, uri): (severity, message)} for every connector down now (judged's first half)."""
    return judged(app, now)[0]


def evaluate(app, now: float | None = None) -> dict:
    """Open an alarm for each connector down, update the open ones' messages, clear those that came back."""
    now = now or time.time()
    want, held = judged(app, now)
    opened = cleared = 0
    with app.pool.connection() as conn, conn.transaction():
        have = {(r, u): (i, m, s) for i, r, u, m, s in conn.execute(
            "SELECT id, rule_id, point_uri, message, severity FROM alarms WHERE rule_id LIKE ? AND cleared_at IS NULL",
            (RULE_PREFIX + "%",))}
        for key, (sev, msg) in want.items():
            if key not in have:
                conn.execute("INSERT OR IGNORE INTO alarms (rule_id, point_uri, message, severity, opened_at, "
                             "start_known, opened_why) VALUES (?,?,?,?,?,1,?)", (*key, msg, sev, now, CONNECTOR_WHY))
                opened += 1
            elif have[key][1:] != (msg, sev):
                conn.execute("UPDATE alarms SET message = ?, severity = ? WHERE id = ?", (msg, sev, have[key][0]))
        for key, (aid, _m, _s) in have.items():
            if key not in want and key[0] not in held:
                conn.execute("UPDATE alarms SET cleared_at = ? WHERE id = ?", (now, aid))
                cleared += 1
    return {"opened": opened, "cleared": cleared}


def labels(app) -> dict[str, str]:
    """A connection's alarm URI: its name, for the alarm list."""
    from baler.single import fieldconn, sources

    out = {"urn:baler:connector/windrow/process": "BACnet/Modbus connector (Windrow)"}
    try:
        out |= {f"urn:baler:connector/{c['kind']}/{c['id']}": f"Connection {c['name']}" for c in fieldconn.connections(app)}
        out |= {f"urn:baler:connector/haystack/{s['id']}": f"Haystack source {s['name']}" for s in sources.sources(app)}
    except Exception:  # noqa: BLE001, S110 - a name is a nicety; the alarm still lists
        pass
    return out
