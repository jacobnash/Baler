"""The engine's live-judging rule checked from outside, both ways (round-3 review, orchestrator ruling; round 5:
two-sided; todo/rule-engine-audit.md).

Each pack rule is evaluated live (alarms.evaluate, the rules loop's path) at a moment T and compared with a
REFERENCE computed here from the stored readings themselves: the rule's own code run over frames this module builds
(his, sib, site_oat, upstream, running, occupied, held, ventilation_required), not over the engine's helpers. Every
value in them is a point's latest stored reading at or before each 5-minute step, kept only where
baler.single.validity says that reading is valid then (THE definition of a valid reading, shared by the engine and
the point status: cadence-aware for a polled point, equipment-aware for a change-of-value one), converted to the
rule's working units (rule_packs.working_units, baler.single.units). The only engine pieces used are evaluate,
rule_packs.needs/working_units and alarms._hq.ref (to name a ref in a filter).

    (a) violations(): every fault that fired is correct: at T the reference, its holds shortened by MARGIN_MIN, says
        the point is in fault: the target and every input it reads valid, its gate on, occupancy itself on for an
        occupied() rule, outside air (the unit's own sensor, else its site's) valid. Catches a fault fired on a
        stale input, with a gate off, on stale outside air: an engine that ignores staleness.
    (b) missed(): every fault that should fire did: where the reference, its holds lengthened by MARGIN_MIN, says
        the point is in fault at T, the engine fired it (or, for an energy-saving rule on equipment serving a
        health and safety space, gave no finding: baler.single.health_safety). Catches over-suppression: a valid
        input read as stale (the change-of-value regression lives here), an engine that never fires.

MARGIN_MIN absorbs the one thing the reference does not copy: the engine holds a condition from the reading it
began at, the reference from its 5-minute steps. Rules on values as stored (`raw`), on a point's own rhythm
(silent, hunting_frame, short_cycles) or on covered()/local_hour() are not referenced here (skipped(); the guards in
tests/test_rule_engine_review.py cover them). Which those are is pinned (SKIPPED, with each one's reason): a rule
that drops out by a change to its code is reported (discovery_drift), not skipped in silence.

FAN_STATUS and RUN_STATUS are the engine's definitions (alarms.FRAME_HELPERS), exclusions included, copied here:
the gate the reference reads must be the gate the rule names (a test checks the copies match).

Used on realistic fixtures (the demo building, the audit and review sites) at moments where gates change and as
inputs go stale, which is what purpose-built fixtures kept missing."""

from __future__ import annotations

import ast
import math
from datetime import datetime, timedelta, timezone

import numpy as np
import pandas as pd

UTC = timezone.utc
ON = {"1", "1.0", "true", "on", "run", "running", "start", "started", "occupied", "occ", "active", "yes", "enabled"}
OFF = {"0", "0.0", "false", "off", "stop", "stopped", "unoccupied", "unocc", "inactive", "no", "idle", "disabled"}
FAN_STATUS = ("discharge and air and fan and run and sensor", "discharge and fan and run and sensor",
              "supply and fan and run and sensor", "fan and run and sensor and not exhaust and not return",
              "fan and status and sensor and not exhaust and not return")
RUN_STATUS = ("run and sensor and not pump and not fan and not compressor", "run and sensor")
STEP = timedelta(minutes=5)
MARGIN_MIN = 15
SKIP_NAMES = ("hunting_frame", "short_cycles", "silent", "covered", "local_hour", "stale", "reversals", "changes")
_QTY = ("temp", "pressure", "flow", "power")
_VENT = ("hospital", "laboratory", "surgical")


def skipped(code: str) -> bool:
    names = {n.id for n in ast.walk(ast.parse(code)) if isinstance(n, ast.Name)}
    return "raw" in names or bool(names & set(SKIP_NAMES))


_RHYTHM = "on a point's own rhythm (hunting_frame): the guards in test_rule_engine_review cover it"
_CYCLES = "on/off events as stored (short_cycles): the guards in test_rule_engine_review cover it"
# THE pack rules this oracle does not reference, each with why (round 7, L6): pinned, so a rule that drops out of
# the oracle by a change to its code (`& ~changes(5).gt(99)` added, a name `raw`) fails discovery_drift(), not
# silently. A rule added to the packs that it skips must be added here, with its reason.
SKIPPED = {
    **{k: _RHYTHM for k in ("ahu_dat_hunting", "ahu_fan_hunting", "ahu_static_hunting", "ahu_valve_hunting",
                            "vav_damper_hunting", "vav_zone_oscillation")},
    **{k: _CYCLES for k in ("boiler_cycling", "chiller_cycling", "plant_cycling_kw", "pump_cycling",
                            "rtu_compressor_cycling")},
    "meter_demand_spike": "values as stored (raw: the 28-day peak) and covered()",
    "meter_night_load": "values as stored (raw: the 7-day peak), local_hour() and covered()",
    "meter_register_back": "values as stored (raw.diff(): a register that went back)",
    "meter_voltage": "values as stored (raw: the 7-day median) and covered()",
    "sensor_flat": "values as stored (raw: a 6-hour window of readings)",
    "sensor_stale": "a point's own reporting (silent(): baler.single.validity, covered by test_validity)",
}


def discovery_drift(rules=None) -> list[str]:
    """Where what the oracle skips (skipped(), by each pack rule's code) differs from SKIPPED: empty when pinned."""
    from baler.single import rule_packs

    rules = rule_packs.RULES if rules is None else rules
    now = {k for k, spec in rules.items() if skipped(spec["code"])}
    return ([f"{k}: now skipped by the oracle (its code: {rules[k]['code']!r}), not in SKIPPED" for k in sorted(now - set(SKIPPED))]
            + [f"{k}: in SKIPPED ({SKIPPED[k]}) but referenced now, or gone from the packs"
               for k in sorted(set(SKIPPED) - now)])


def _ref_id(rec, tag):
    v = rec.get(tag)
    return getattr(v, "id", None)


def _is_cov(rec) -> bool:
    return any(str(rec.get(t) or "").lower() == "cov" for t in ("hisMode", "hisInterpolate")) or "cov" in rec


def _num(x):
    if isinstance(x, (bool, int, float)):
        return float(x)
    s = str(x).strip().lower()
    if s in ON:
        return 1.0
    if s in OFF:
        return 0.0
    try:
        return float(s)
    except ValueError:
        return np.nan


class Readings:
    """The stored readings and records at one moment T, read once each."""

    def __init__(self, app, at: datetime):
        self.app, self.at = app, at
        self.samples: dict = {}
        self.recs: dict = {}
        self.q: dict = {}

    def read(self, flt, n=10000):
        if flt not in self.q:
            self.q[flt] = list(self.app.backend.read_filter(flt, n))
            for r in self.q[flt]:
                self.recs.setdefault(r["id"].id, r)
        return self.q[flt]

    def rec(self, pid):
        if pid not in self.recs:
            import openhay as oh

            self.recs[pid] = self.app.backend.read_ids([oh.Ref(pid)])[0] or {}
        return self.recs[pid]

    def his(self, pid):
        """(sample times s, values) up to T, from well before any frame (validity's window and ceiling)."""
        if pid not in self.samples:
            from baler import haystack_api as ha
            from baler.single import history as hist

            start = self.at - timedelta(days=3, hours=6)
            with self.app.pool.connection() as conn:
                got = list(hist.read_range(conn, ha.ref_to_uri(pid), start, self.at + timedelta(seconds=1)))
            got = [(t, v) for t, v in got if t <= self.at]
            self.samples[pid] = (np.array([t.timestamp() for t, _ in got], float), [v for _, v in got])
        return self.samples[pid]

    def point(self, pid):
        """The point as baler.single.validity takes it."""
        from baler.single import alarms

        t, _ = self.his(pid)
        pt = {"times": t, "cov": _is_cov(self.rec(pid))}
        e = _ref_id(self.rec(pid), "equipRef")
        if pt["cov"] and e:
            ts = [self.his(r["id"].id)[0] for r in self.read(f"point and his and equipRef=={alarms._hq.ref(e)}")
                  if r["id"].id != pid]
            pt["equip_times"] = np.concatenate(ts) if ts else None
        return pt

    def valid(self, pid, at_s):
        from baler.single.validity import validity

        return validity(self.point(pid), at_s)

    def series(self, pid, grid_s, units):
        """The point's valid value at each grid time (NaN where not valid), in the rule's working unit."""
        from baler.single import units as un

        rec = self.rec(pid)
        t, v = self.his(pid)
        ok, _ = self.valid(pid, grid_s)
        k = np.searchsorted(t, grid_s, side="right") - 1
        vals = np.where(ok, np.array([_num(v[j]) if j >= 0 else np.nan for j in k], float), np.nan)
        unit = rec.get("unit") if isinstance(rec.get("unit"), str) and rec.get("unit") else None
        if units and unit is None and str(rec.get("kind")) != "Bool" and any(q in rec for q in _QTY):
            return np.full(len(grid_s), np.nan)  # a quantity with no unit: nothing says what it is in
        if units and unit:
            want = units.get(un.dimension(unit))
            if want and want != unit:
                vals = np.asarray(un.convert(vals, unit, want), float)
        return vals


def reference(app, key, at: datetime, margin: int, rd: Readings | None = None) -> dict:
    """{point id: value} the reference says is in fault at `at`, every hold changed by `margin` minutes."""
    from baler.single import alarms, rule_packs

    spec = rule_packs.RULES[key]
    rd = rd or Readings(app, at)
    units = rule_packs.working_units({"pack_rule": key, **spec})
    look = spec["lookback_min"] + 120 + abs(margin)
    grid = pd.date_range(end=at, periods=int(look * 60 / STEP.total_seconds()) + 1, freq=STEP)
    gs = np.array([t.timestamp() for t in grid], float)
    ids = [r["id"].id for r in rd.read(spec["filter"])]
    if not ids:
        return {}
    his = pd.DataFrame({p: rd.series(p, gs, units) for p in ids}, index=grid)
    equip = {p: _ref_id(rd.rec(p), "equipRef") for p in ids}
    site = {p: _ref_id(rd.rec(p), "siteRef") for p in ids}

    def col(pid_of):
        return pd.DataFrame({p: (rd.series(q, gs, units) if q else np.full(len(gs), np.nan))
                             for p, q in pid_of.items()}, index=grid)

    def first_on(filters, owner):
        for f in ((filters,) if isinstance(filters, str) else filters):
            got = rd.read(f"({f}) and equipRef=={alarms._hq.ref(owner)}", 50) if owner else []
            if got:
                return got[0]["id"].id
        return None

    def supplier(p):
        er = rd.rec(equip[p]) if equip[p] else {}
        return _ref_id(er, "airRef") or _ref_id(er, "ahuRef")

    def sib(flt):
        return col({p: first_on(flt, equip[p]) for p in ids})

    def upstream(flt):
        return col({p: first_on(flt, supplier(p)) for p in ids})

    def site_oat():
        by_site = {}
        for r in rd.read("(outside or weather) and air and temp and sensor and point"):
            s = _ref_id(r, "siteRef")
            if s and (s not in by_site or "weather" not in r):  # a building's own sensor first
                by_site[s] = r["id"].id
        return col({p: by_site.get(site[p]) for p in ids})

    def status(flt, air=False):
        def owner(p):
            e = equip[p]
            if not air or not e or not supplier(p) or any(m in rd.rec(e) for m in ("ahu", "rtu", "airHandlingEquip")):
                return e
            return supplier(p)
        return col({p: first_on(flt, owner(p)) for p in ids})

    def running(flt, air=False):
        return status(flt, air).eq(1)

    def occupied():
        o = sib("occupied and sensor")
        return o.eq(1).where(o.notna(), status(FAN_STATUS, air=True).eq(1))

    def held(cond, minutes):
        c = cond.fillna(False).astype(bool)
        n = max(0, int((minutes + margin) * 60 / STEP.total_seconds()))
        return c.astype(float).rolling(n + 1, min_periods=n + 1).min().fillna(0).astype(bool) if n else c

    def ventilation_required():
        marked = {r["id"].id for r in rd.read("criticalVentilation")}
        for r in rd.read("site and primaryFunction"):
            if any(w in "".join(ch for ch in str(r["primaryFunction"]).lower() if ch.isalnum()) for w in _VENT):
                marked.add(r["id"].id)
        return pd.DataFrame({p: [equip[p] in marked or site[p] in marked] * len(grid) for p in ids}, index=grid)

    ns = {"pd": pd, "np": np, "math": math, "his": his, "sib": sib, "upstream": upstream, "site_oat": site_oat,
          "running": running, "occupied": occupied, "held": held, "ventilation_required": ventilation_required,
          "FAN_STATUS": FAN_STATUS, "RUN_STATUS": RUN_STATUS}
    tree = ast.parse(spec["code"])
    last = tree.body.pop() if tree.body and isinstance(tree.body[-1], ast.Expr) else None
    exec(compile(tree, "<rule>", "exec"), ns)  # noqa: S102 - the oracle runs the rule code under test, as the engine does
    r = eval(compile(ast.Expression(last.value), "<rule>", "eval"), ns) if last is not None else ns["result"]
    if isinstance(r, pd.Series):
        r = r.to_frame()
    return {p: v for p, v in r.iloc[-1].items()
            if (isinstance(v, str) and v) or (not isinstance(v, str) and v is not None and v == v and bool(v))}  # noqa: PLR0124 - v == v is False for NaN


def _hs_masked(app, key) -> set:
    """The equips an energy-saving rule gives no finding on (health and safety first: baler.single.health_safety)."""
    from baler.single import health_safety, rule_packs

    rule = {"id": key, "form": "frame", "pack_rule": key, **rule_packs.RULES[key]}
    return {str(e).lstrip("@") for e in health_safety.serving(app)} if health_safety.energy_saving(rule, app) else set()


def _check(app, at, keys, side) -> list[str]:
    from baler.single import alarms, rule_packs

    out, rd = [], Readings(app, at)
    out += [f"oracle discovery: {d}" for d in discovery_drift() if keys is None or d.split(":")[0] in keys]
    for key in sorted(keys or rule_packs.RULES):
        spec = rule_packs.RULES[key]
        if key in SKIPPED or skipped(spec["code"]):
            continue
        res = alarms.evaluate(app, {"id": key, "form": "frame", "pack_rule": key, **spec}, now=at)
        if not res.get("ok"):
            out.append(f"{key}: {res.get('error')}")
            continue
        fired = set(res.get("matches") or {})
        if side == "a":
            want = reference(app, key, at, -MARGIN_MIN, rd)
            for p in sorted(fired - set(want)):
                ok, why = rd.valid(p, at.timestamp())
                out.append(f"(a) {key} fired on {p} at {at:%Y-%m-%d %H:%M}Z; the reference says no fault"
                           + ("" if ok else f" (its target: {why})"))
        else:
            want = reference(app, key, at, MARGIN_MIN, rd)
            hs = _hs_masked(app, key)
            for p in sorted(set(want) - fired):
                if str(_ref_id(rd.rec(p), "equipRef") or "").lstrip("@") in hs:
                    continue  # health and safety first: no finding, said so
                why = (res.get("not_judged") or {}).get(p)
                out.append(f"(b) {key} did not fire on {p} at {at:%Y-%m-%d %H:%M}Z; the reference says it is in "
                           f"fault (the engine: {why.get('reason') if isinstance(why, dict) else 'clean'})")
    return out


def violations(app, at: datetime, keys=None) -> list[str]:
    """(a) every fault that fired is correct."""
    return _check(app, at, keys, "a")


def missed(app, at: datetime, keys=None) -> list[str]:
    """(b) every fault that should fire did."""
    return _check(app, at, keys, "b")


def gate_changes(app, start: datetime, end: datetime, limit=4) -> list[datetime]:
    """Moments a fan or run status went from on to off in [start, end): each plus 5 and plus 14 minutes."""
    from baler import haystack_api as ha
    from baler.single import history as hist

    pts = [r["id"].id for f in ("fan and run and sensor", "run and sensor") for r in app.backend.read_filter(f, 1000)]
    moments = []
    with app.pool.connection() as conn:
        for p in dict.fromkeys(pts):
            prev = None
            for t, v in hist.read_range(conn, ha.ref_to_uri(p), start, end):
                on = str(v).strip().lower() in ON
                if prev and not on:
                    moments += [t + timedelta(minutes=5), t + timedelta(minutes=14)]
                    if len(moments) >= 2 * limit:
                        break
                prev = on
            if len(moments) >= 2 * limit:
                break
    return sorted(set(moments))
