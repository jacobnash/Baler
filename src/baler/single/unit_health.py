"""
THE one definition of a unit's health (#403): healthy, fault or not judged, with the reasons in words.

A unit (equipment) is healthy only if every rule that applies to it RAN, with its result inside that rule's
freshness window as of the time judged (the injected `now`, never the wall clock), and found nothing. Otherwise it
is not judged, naming each rule that could not check it and why ("Sensor flatlined: stopped, out of memory, since
..."; "... last ran 3 h ago, older than its 15 min window"). A fault found still makes it a fault. A unit with an
open finding is never healthy: it reads with that finding (raised by hand, or a fault not happening now). Unknown
applicability (a filter that can't be read, a rule with no recorded run) is not judged, never healthy.

    rules(app, now)          THE one reader of "did rule R check target T as of now", for every rule: a periods
                             calc (its live version; a rule moved to a calc is the calc), or a rule on the rules
                             loop. From calc_unchecked.unchecked_targets, the calc's last_error (a global "*: ..."
                             covers every target, rows or not), its enabled flag (switched off by a person: does
                             not apply; switched off after failing: a failure), when it last ran against its
                             window, and whether it is catching up. Nothing else reads calc_unchecked or
                             last_error for a health claim.
    missed(app, uris, now)   the rules that apply to any of `uris` and could not check them as of now
    finding_missed(app, f, now)   the same for one finding's own rule and unit (judgeable() asks it)
    reporting_check(app, now, pack_rule)   for point_status: which points a reporting rule covers, and which of
                             them it could not check
    checks_of(rec, uris, points, checks, markers, words)   #466: which rules judge a unit (a rule about its kind of
                             equipment: Rule.kinds, rule_packs.kinds) and which of them ran on it now, could not
                             (points missing: rule_packs.can_run, the answer Tagging reads too; data too coarse or
                             an input unknown: the rule's last word, rule_judgement; a failure: missed), are not
                             applicable (an optional component) or are switched off
    units(app, site, findings, rep, now, tz)   every unit of a site in exactly one state, in words: Today's
                             census, header and Every unit, the export's not-judged sheet, Alarms and the dashboard
                             report (faults.judgement), a dashboard's caveat and the API read it

A unit no check for its kind ran on is not judged ("none of its 15 checks can run: ..."); one some ran on and found
nothing, the others unable to run for want of points or data, is "partly checked" ("Healthy on 11 of 15 checks; not
checked: ..."), never counted healthy; a failure of any rule that applies (#403) still makes it not judged. A rule
naming no kind of equipment (the sensor health pack, a person's rule over "point and his") never makes a unit
judged, but its failure on the unit's points is still a reason it is not.

A rule's freshness window: WINDOW_RUNS of its runs (a calc's refresh_s, the rules loop's LOOP_EVERY_S), at least
WINDOW_MIN_S. A series calc never judges a unit, so its skipped targets (caveat iii) don't arise here; a staged
version writes no failures (caveat iv), so only the live version is read.
"""

from __future__ import annotations

import json
import logging
import re
from dataclasses import dataclass, field

log = logging.getLogger(__name__)

WINDOW_MIN_S = 900.0   # a rule's result is current for at least 15 minutes after it ran
WINDOW_RUNS = 3        # or three of its runs, whichever is longer
LOOP_EVERY_S = 60.0    # the rules loop's pass (App.start_background rules_every)

# Every way a reason says "not judged", as a stable machine code; each reason that leaves this module (the API,
# the export, the census) carries one beside its words: {"code": ..., "words": ...}. THE one list: another
# source of "not judged" (device and connector health, #428) adds its codes here, and reason() refuses any other.
REASONS = (
    "rule_failed",                 # a rule's run failed as a whole: a global last_error, or the reader's "*" entry
    "target_unchecked",            # a rule ran but could not check this target (a calc_unchecked row, or a
                                   # targeted last_error part)
    "filter_unreadable",           # what a rule applies to can't be read (its filter, or the reader, raised)
    "switched_off_after_failure",  # the engine switched the calc off after it kept failing (its error kept)
    "rule_never_ran",              # a rule that applies has no recorded run
    "rule_stale",                  # a rule's last run is older than its freshness window as of now
    "catching_up",                 # a calc is behind, catching up through its history: not judged up to now
    "not_reporting",               # some or all of the unit's points have not reported for not_reporting_minutes
    "no_trended_points",           # the unit has no point with history
    "no_rule_checks",              # no enabled rule that judges units applies to it (only data-health rules, or none)
    "finding_not_judged",          # an open or fixed finding on it can't be judged now (its points' data, its clear
                                   # check, or its own rule: the finding's words say which)
    "time_not_judged",             # time a rule could not judge, the time itself: a fault calc's calc_failed time
                                   # (Today: in the last day; a finding's clear clock: the days it covers), the
                                   # engine's data spans of it (rule_runs data = 1, "*" or per target), and a
                                   # target's spans from earlier runs that the reader still lists (unchecked_now)
    "other_source",                # another registered source of "not judged" (findings_morning.NOT_JUDGED) that
                                   # gave no code of its own, or one that raised
    "rule_switched_off",           # a stored open fault's own rule is switched off by a person: nothing judges it now
    "rule_deleted",                # a stored open fault's own rule no longer exists: nothing judges it now
    "points_missing",              # a rule for its kind can't run on it: a point it looks at, or reads beside that
                                   # one, is missing (rule_packs.can_run, #466)
    "rule_could_not_judge",        # a rule for its kind ran, and its last word on the unit's points was "not judged"
                                   # (data too coarse, no run status: rule_judgement, #466)
    "sensor_stuck",                # a rule for its kind ran, and a point it reads on the unit is stuck at one
                                   # value (point_status.stuck, #474): reporting, but its result can't be trusted
)

# A reason's cause in a few words, by code, for a sentence about many (the export's cover, a dashboard tile): what
# stopped the judging, never a guess at it ("points stopped reporting" only when they did)
CAUSE = {
    "rule_failed": "its rule failed", "target_unchecked": "its rule could not check it",
    "filter_unreadable": "what its rule applies to can't be read", "switched_off_after_failure": "its rule failed",
    "rule_never_ran": "its rule has no run recorded", "rule_stale": "its rule has not run lately",
    "catching_up": "its rule is catching up", "not_reporting": "its points stopped reporting",
    "no_trended_points": "it has no trended points", "no_rule_checks": "no rule checks it",
    "finding_not_judged": "its data can't be judged", "time_not_judged": "a rule could not judge some of its time",
    "other_source": "another check failed", "rule_switched_off": "its rule is switched off",
    "rule_deleted": "its rule was deleted", "points_missing": "points a rule needs are missing",
    "rule_could_not_judge": "a rule could not judge its data", "sensor_stuck": "a sensor it reads is stuck",
}
RULE_CODES = ("rule_failed", "target_unchecked", "filter_unreadable", "switched_off_after_failure", "rule_never_ran",
              "rule_stale", "catching_up", "rule_switched_off", "rule_deleted")


def reason(code: str, words: str) -> dict:
    """A not-judged reason as it leaves this module. A code not in REASONS is a programming error."""
    if code not in REASONS:
        raise ValueError(f"unit_health: {code!r} is not in REASONS: add it there")
    return {"code": code, "words": words}


# #469: "accepted": nothing else on it now but a fault a person closed as won't fix (accepted, or set aside as a
# false finding): never counted healthy, said with what was decided
STATES = ("fault", "fault_earlier", "open_finding", "healthy", "partly_checked", "accepted", "not_judged",
          "not_reporting", "out_of_service")
# Each state in the words Today's header uses (a list joined with commas: no comma inside one): a census said
# anywhere else (the dashboard tile, the Alarms page)
STATE_WORDS = {"fault": "fault", "fault_earlier": "fault earlier (not now)", "open_finding": "open finding (raised by hand)",
               "healthy": "healthy", "partly_checked": "partly checked", "accepted": "closed as won't fix",
               "not_judged": "not judged",
               "not_reporting": "not reporting", "out_of_service": "out of service"}


def census_words(counts: dict, full: int | None = None) -> str:
    """{state: units} in words, in STATES order, the empty ones left out: "1 fault, 2 healthy, 1 not judged"; with
    `full` (how many were fully checked), then " · 2 of 4 units fully checked", as Today's header says it."""
    words = ", ".join(f"{counts[k]} {STATE_WORDS[k]}" for k in STATES if counts.get(k))
    n = sum(counts.get(k, 0) for k in STATES)
    if full is None or not n:  # no units in scope (a scope naming no site that exists): nothing to say
        return words
    return f"{words}{' · ' if words else ''}{full} of {n} unit{'s' if n != 1 else ''} fully checked"


_TARGETED = re.compile(r"(urn:\S+?): (.+)", re.DOTALL)


def window_s(every_s: float | None) -> float:
    return max(WINDOW_MIN_S, WINDOW_RUNS * float(every_s or LOOP_EVERY_S))


def span(secs: float) -> str:
    """A length of time in a few characters: "15 min", "3 h", "2 d"."""
    if secs < 3600:
        return f"{max(1, round(secs / 60))} min"
    if secs < 2 * 86400:
        return f"{secs / 3600:.0f} h"
    return f"{secs / 86400:.0f} d"


def failed_words(err: str | None) -> str:
    """A run's error in a few words: "stopped, out of memory"; "failed: ZeroDivisionError: division by zero"."""
    e = " ".join(str(err or "unknown error").split())
    low = e.lower()
    if "memory" in low:
        return "stopped, out of memory"
    if "limit of time" in low or "out of time" in low or "timed out" in low or "timeout" in low:
        return "stopped, out of time"
    return f"failed: {e[:200]}"


def _per_target(err: str) -> dict[str, str] | None:
    """A last_error of one or more "<target URI>: <error>" parts: {target: error}. None when it is global (a
    "*: ..." part, or any part that names no target): it covers every target."""
    out = {}
    for part in err.split("; "):
        m = _TARGETED.fullmatch(part.strip())
        if not m or m.group(1) == "*":
            return None
        out[m.group(1)] = m.group(2)
    return out or None


@dataclass
class Rule:
    """One rule's outcome, what it applies to now and what it could not check (as of `now`: whole)."""
    key: str                      # the rule_id its alarms carry
    name: str
    pack_rule: str | None
    data_health: bool             # it checks a unit's sensors, not the unit: alone it doesn't make a unit judged
    off: bool                     # switched off by a person: it does not apply
    targets: frozenset | None     # point or equipment URIs it applies to now; None: can't be told
    whole: tuple | None = None    # (code, words): why it checked none of its targets as of now
    whole_at: float | None = None
    unchecked: dict = field(default_factory=dict)  # target -> (since, why)
    calc_id: int | None = None
    last_ran: float | None = None
    every_s: float = LOOP_EVERY_S
    failed: tuple | None = None   # (code, words): a failure that covers every target (before the freshness check)
    behind: bool = False
    kinds: tuple = ()             # the kinds of equipment it judges (rule_packs.kinds); () : not about a unit (#466)
    flt: str | None = None        # the filter it runs with
    code: str | None = None       # its code: the points it reads beside its target (rule_packs.can_run)

    def applies(self, uris) -> set | None:
        """The ones of `uris` it applies to (None: it might apply to any: its targets can't be read)."""
        if self.off:
            return set()
        return None if self.targets is None else {u for u in uris if u in self.targets}

    def missed(self, uris) -> tuple[str, str, float | None] | None:
        """(code, why, since) when it applies to any of `uris` and could not check them as of now; None when it checked
        them, or doesn't apply."""
        hit = self.applies(uris)
        if hit is not None and not hit:
            return None
        if self.whole:
            return self.whole[0], self.whole[1], self.whole_at
        bad = sorted(t for t in hit if t in self.unchecked)
        return ("target_unchecked", self.unchecked[bad[0]][1], self.unchecked[bad[0]][0]) if bad else None


# ------------------------------------------------------------------ the run history (rule_runs)

KEEP_RUNS_S = 400 * 86400  # how far back the run history is kept: a fix's clear days are read from it


def record_run(conn, key: str, at: float, error: str | None, every_s: float = LOOP_EVERY_S,
               unchecked: dict | None = None) -> None:
    """Record one run of rule `key` at `at` in its run history: clean (error None) or failed as a whole, and the
    targets it could not check ({target: why}). Runs with one outcome, each inside its window of the last, extend one
    span; a change of outcome, or a gap longer than the window, starts a new one. The rules loop (alarms.record_run)
    and the calcs engine (record_calc_run) call it after each run; clear_check and verify read it (unjudged). One
    transaction (BEGIN IMMEDIATE: the write lock before the read), so two writers of one rule (the loop and POST
    /rules/<id>/run) never extend a span past the other's run."""
    w = window_s(every_s)
    with conn.transaction():
        for target, err in [("*", error), *sorted((unchecked or {}).items())]:
            last = conn.execute("SELECT rowid, end, error FROM rule_runs WHERE key = ? AND target = ? AND data = 0 "
                                "ORDER BY end DESC, rowid DESC LIMIT 1", (key, target)).fetchone()
            if last and (last[2] is None) == (err is None) and 0 <= at - last[1] <= w:
                conn.execute("UPDATE rule_runs SET end = ?, error = ?, window = ? WHERE rowid = ?",
                             (at, str(err)[:2000] if err else None, w, last[0]))
            else:
                conn.execute("INSERT INTO rule_runs (key, target, start, end, error, window) VALUES (?, ?, ?, ?, ?, ?)",
                             (key, target, at, at, str(err)[:2000] if err else None, w))
                conn.execute("DELETE FROM rule_runs WHERE key = ? AND target = ? AND end < ?",
                             (key, target, at - KEEP_RUNS_S))


def record_unjudged(conn, key: str, spans) -> None:
    """Time rule `key` did not judge, as the calcs engine found it while judging (calc_failed: a step that raised,
    or had nothing to judge): each (target or "*", from, to, why) is a span of its run history over the time it
    covers (data = 1: that time, not a run's window), whatever runs came after. One already held is not added."""
    with conn.transaction():
        for target, a, b, why in spans:
            if conn.execute("SELECT 1 FROM rule_runs WHERE key = ? AND target = ? AND data = 1 AND start <= ? AND "
                            "end >= ?", (key, target, a, b)).fetchone():
                continue
            conn.execute("DELETE FROM rule_runs WHERE key = ? AND target = ? AND data = 1 AND start >= ? AND end <= ?",
                         (key, target, a, b))
            conn.execute("INSERT INTO rule_runs (key, target, start, end, error, window, data) VALUES (?, ?, ?, ?, ?, 0, "
                         "1)", (key, target, a, b, str(why or "not judged")[:2000]))


def _calc_failed_spans(conn, cid: int, since: float | None = None, a: float | None = None,
                       b: float | None = None) -> list[tuple]:
    """(target, from, to, why) of the live version's calc_failed records (stage 0, every kind): those written since
    `since` (a pass), or those over [a, b]."""
    q = ("SELECT f.target, f.from_ts, f.to_ts, f.kind, f.error FROM calc_failed f JOIN calcs c ON c.id = f.calc_id "
         "AND c.version = f.version WHERE f.calc_id = ? AND f.stage = 0")
    args: list = [cid]
    if since is not None:
        q += " AND f.last_at >= ?"
        args.append(since)
    if a is not None:
        q += " AND f.from_ts < ? AND f.to_ts > ?"
        args += [b, a]
    from baler.single import calc_failed

    return [(t, x, y, "no data to judge" if kind == calc_failed.ABSENT else (err or "a step raised"))
            for t, x, y, kind, err in conn.execute(q, args).fetchall()]


def unchecked_now(row, latest_run: float | None) -> bool:
    """Whether a row of calc_unchecked.unchecked_targets (target, at, reason, spans, now: read by position; spans
    ((from, to), ...) its time still not judged; now: the calc's latest run itself could not check it) says its target
    was not checked as of that run. True when its 5th field is true (or missing: not known), no run is recorded
    (`latest_run` None), it has no span, or a span is open (no end) or malformed. Otherwise its spans are time from
    earlier runs, judged since: past time not judged (unjudged(): time_not_judged for the days they cover), not "not
    checked now" (#403 integrate ruling 2, review HIGH-1: span ends are data time, never compared with a run's wall
    time). Never raises: anything it can't read is "not checked now" (review MEDIUM-1)."""
    try:
        if latest_run is None or len(row) < 5 or row[4] or not row[3]:
            return True
        for sp in row[3]:
            if isinstance(sp, (str, bytes)) or len(sp) != 2:
                return True
            a, b = float(sp[0]), sp[1]
            if b is None or isinstance(b, bool) or not isinstance(b, (int, float)) or not (a <= float(b)):
                return True
        return False
    except Exception:  # noqa: BLE001 - a span it can't read: not checked now
        return True


def record_calc_run(app, cid: int, d: dict, at: float, err: str | None, behind: bool,
                    since: float | None = None) -> None:
    """A periods calc's run (calc_engine.tick, after it settled calc_unchecked), in the run history: failed as a
    whole (a global error, the reader's every-target entry, or behind: catching up, not judged up to now), the
    targets the reader lists, and the time its steps could not judge (calc_failed records the pass wrote, from
    `since`, its start: a step that raised among good ones leaves the run itself without an error). Never raises: a
    run is recorded or not, never stops the engine."""
    from baler.single import calc_engine, calc_unchecked

    key = d.get("rule_id") or f"calc:{cid}"
    try:
        whole = None
        unchecked: dict = {}
        try:
            rows = calc_unchecked.unchecked_targets(app, cid)
        except Exception as exc:  # noqa: BLE001 - rule 7: unreadable is not judged
            rows, whole = [], f"what it could not check can't be read ({type(exc).__name__}: {exc})"
        for row in rows:
            if row[0] == calc_unchecked.ALL:
                whole = whole or row[2]
            elif unchecked_now(row, at):
                unchecked[row[0]] = row[2]
        if err:
            per = _per_target(err)
            if per is None:
                whole = whole or err
            else:
                for t, why in per.items():
                    unchecked.setdefault(t, why)
        if behind and not whole:
            whole = "catching up through its history: not judged up to now yet"
        with app.pool.connection() as conn:
            if since is not None:
                record_unjudged(conn, key, _calc_failed_spans(conn, cid, since=since))
            record_run(conn, key, at, whole, calc_engine.refresh_s(d), unchecked)
    except Exception:
        log.warning("unit_health: calc %s run not recorded", cid, exc_info=True)


def _spans(conn, key: str, target: str, a: float, b: float, data: int = 0) -> list[tuple]:
    """(start, end, error, window, rowid) of `key`'s spans for `target` that may bear on [a, b], by start: its runs
    (data 0), or the time the engine found it could not judge (data 1)."""
    return conn.execute("SELECT start, end, error, window, rowid FROM rule_runs WHERE key = ? AND target = ? AND "
                        "data = ? AND start <= ? ORDER BY start, end, rowid", (key, target, data, b)).fetchall()


def _minus(segs: list[tuple], cut: tuple) -> list[tuple]:
    a, b = cut
    out = []
    for x, y in segs:
        if b <= x or a >= y:
            out.append((x, y))
            continue
        if x < a:
            out.append((x, a))
        if b < y:
            out.append((b, y))
    return out


def calc_ids(app, key: str) -> list[int]:
    """The periods calcs that run as rule `key` (its rule_id, or "calc:<id>")."""
    return [r.calc_id for r in _load(app) if r.key == key and r.calc_id is not None]


def unjudged(app, key: str, uris, a: float, b: float, name: str | None = None, tz: str = "UTC") -> list[dict]:
    """The times in [a, b] rule `key` did not judge any of `uris`, from its run history: a run vouches for its window
    after it; a failed run leaves it unjudged until a clean run after it; a span of runs that could not check one of
    `uris` leaves that time unjudged. Each: {"start", "end", "code", "words"} (a REASONS code). Fail toward not
    judged: no recorded run is unjudged time ("rule_never_ran", or "rule_stale" after an earlier run)."""
    if b <= a:
        return []
    with app.pool.connection() as conn:
        runs = _spans(conn, key, "*", a, b)
        # a target's runs that could not check it (data 0): target_unchecked; time of it the engine could not judge
        # (data 1, and calc_failed below): time_not_judged, the time itself (#403 integrate ruling 2)
        bad_t = [(t, *x, d_) for t in sorted(set(uris)) for d_ in (0, 1) for x in _spans(conn, key, t, a, b, d_)]
        data = [(x, y, err) for x, y, err, _w, _r in _spans(conn, key, "*", a, b, 1)]
        # backstop: calc_failed records the engine wrote before it recorded them here (#403 round 3), read too
        for cid in calc_ids(app, key):
            for t, x, y, why in _calc_failed_spans(conn, cid, a=a, b=b):
                if t == "*":
                    data.append((x, y, why))
                elif t in uris:
                    bad_t.append((t, x, y, why, 0, None, 1))
    good = []
    for s0, e0, err, w, _r in runs:
        if err is None:
            good.append((s0, e0 + w))
    failed = []
    for s0, e0, err, w, rid in runs:
        if err is not None:  # unjudged until a clean run after it (one at the same moment, recorded after it)
            nxt = min((x for x, _y, e, _w, r in runs if e is None and (x > s0 or (x == s0 and r > rid))), default=None)
            stop = min(e0 + w, nxt) if nxt is not None else e0 + w
            failed.append((s0, max(stop, e0), err))
    failed += [(x, y, "\0" + str(why)) for x, y, why in data]  # the time itself, whatever runs came after
    # the covered time: clean runs' windows, less what a failure took
    cover = []
    for g in sorted(good):
        if cover and g[0] <= cover[-1][1]:
            cover[-1] = (cover[-1][0], max(cover[-1][1], g[1]))
        else:
            cover.append(g)
    for f0, f1, _e in failed:
        cover = _minus(cover, (f0, f1))
    gaps = [(a, b)]
    for c in cover:
        gaps = _minus(gaps, c)
    out = []
    label = name or key
    for g0, g1 in gaps:
        if g1 - g0 <= 0:
            continue
        why = next((e for f0, f1, e in sorted(failed, key=lambda x: not x[2].startswith("\0"))
                    if f0 < g1 and f1 > g0), None)
        if why is not None and why.startswith("\0"):  # time a calc's steps could not judge (calc_failed)
            code, words = "time_not_judged", f"could not judge this time ({failed_words(why[1:])})"
        elif why is not None and why.startswith("catching up"):
            code, words = "catching_up", why
        elif why is not None:
            code, words = "rule_failed", failed_words(why)
        elif any(s0 <= g0 for s0, *_x in runs):
            code, words = "rule_stale", "no run recorded"
        else:
            code, words = "rule_never_ran", "no run recorded"
        out.append({"start": g0, "end": g1, "code": code, "words": words})
    for t, s0, e0, err, w, _r, is_data in bad_t:
        x, y = max(a, s0), min(b, e0 + w)
        if y > x:
            out.append({"start": x, "end": y, "code": "time_not_judged", "words": f"could not judge this time "
                        f"({failed_words(err)})"} if is_data else
                       {"start": x, "end": y, "code": "target_unchecked", "words": failed_words(err)})
    from baler.single import findings as fx

    for g in out:
        g["words"] = f"{label}: {g['words']}, {fx.local(g['start'], tz)} to {fx.local(g['end'], tz)}"
    return sorted(out, key=lambda g: (g["end"], g["start"]))


def _span_now(app, keys, now: float) -> dict:
    """{key: (start, end, error, window)}: each rule's latest span of runs begun by `now`, from the run history."""
    if not keys:
        return {}
    with app.pool.connection() as conn:
        rows = conn.execute(
            "SELECT key, start, end, error, window FROM rule_runs r WHERE target = '*' AND data = 0 AND start <= ? "
            "AND key IN "
            f"({','.join('?' * len(keys))}) ORDER BY start", (now, *keys)).fetchall()
    return {k: (s0, e0, err, w) for k, s0, e0, err, w in rows}


_CACHE: dict = {}


def _signature(conn) -> tuple:
    return tuple(conn.execute(
        "SELECT (SELECT group_concat(id || ':' || enabled || ':' || version || ':' || coalesce(last_run_at, '') || "
        "':' || coalesce(last_error, '') || ':' || behind, '|') FROM calcs WHERE shape = 'periods'), "
        "(SELECT group_concat(calc_id || ':' || target || ':' || at || ':' || reason, '|') FROM calc_unchecked), "
        "(SELECT group_concat(id || ':' || enabled || ':' || coalesce(calc_id, '') || ':' || filter || ':' || "
        "coalesce(last_run_at, '') || ':' || coalesce(last_error, '') || ':' || coalesce(pack_rule, '') || ':' || "
        "code, '|') FROM rules)").fetchone())


def _targets(app, flt: str | None) -> frozenset | None:
    """The point or equipment URIs a filter matches now; None when it can't be read. Cached per graph."""
    from baler import haystack_api as ha

    key = ("t", id(app.store), app.store.generation, flt)
    if key in _CACHE:
        return _CACHE[key]
    try:
        got = frozenset(ha.ref_to_uri(r["id"].id) for r in app.backend.read_filter(flt, None)) if flt else None
    except Exception:
        log.warning("unit_health: rule filter %r not readable", flt, exc_info=True)
        got = None
    if len([k for k in _CACHE if k[0] == "t"]) > 2000:
        for k in [k for k in _CACHE if k[0] == "t"]:
            _CACHE.pop(k, None)
    _CACHE[key] = got
    return got


def _load(app) -> list[Rule]:
    """Every rule as stored (cached until a run, a failure, a switch or the graph changes); `as_of` adds time."""
    from baler.single import calc_engine, calc_quality, calc_unchecked, rule_packs

    with app.pool.connection() as conn:
        sig = _signature(conn)
        key = ("r", id(app), id(app.store), app.store.generation, sig)
        got = _CACHE.get("rules")
        if got and got[0] == key:
            return got[1]
        calcs_rows = conn.execute(
            "SELECT c.id, c.name, c.enabled, c.last_error, c.last_run_at, c.behind, v.definition FROM calcs c JOIN "
            "calc_versions v ON v.calc_id = c.id AND v.version = c.version WHERE c.shape = 'periods' ORDER BY c.id"
        ).fetchall()
        cols = {r[1] for r in conn.execute("PRAGMA table_info(rules)")}
        # two fixed statements, nothing pasted in (tests/test_query_values.py): a database before the run columns
        loop_rows = conn.execute(
            "SELECT id, name, filter, enabled, pack_rule, last_run_at, last_error, code FROM rules WHERE calc_id IS "
            "NULL ORDER BY id" if "last_run_at" in cols else
            "SELECT id, name, filter, enabled, pack_rule, NULL, NULL, code FROM rules WHERE calc_id IS NULL ORDER BY id"
        ).fetchall()
    out: list[Rule] = []
    for cid, name, enabled, last_error, last_run, behind, definition in calcs_rows:
        d = json.loads(definition)
        r = Rule(key=d.get("rule_id") or f"calc:{cid}", name=d.get("name") or name, pack_rule=d.get("pack_rule"),
                 data_health=d.get("pack_rule") in calc_quality.HEALTH, off=not enabled and not last_error,
                 targets=_targets(app, d.get("targets")), calc_id=cid, last_ran=last_run,
                 every_s=calc_engine.refresh_s(d), behind=bool(behind),
                 kinds=rule_packs.kinds(d.get("pack_rule"), d.get("targets")), flt=d.get("targets"),
                 code=d.get("expr"))
        if r.off:
            out.append(r)
            continue
        try:  # (target, at, reason, ...): read by position, later fields (a span) tolerated
            rows = calc_unchecked.unchecked_targets(app, cid)
        except Exception as exc:  # noqa: BLE001 - rule 7: a reader that raises never reads as judged
            r.targets = None
            r.failed = ("filter_unreadable", f"what it could not check can't be read ({type(exc).__name__}: {exc})")
            rows = []
        for row in rows:  # a target listed is not judged as of now unless its spans all ended before the latest run (unchecked_now)
            t, at, why = row[0], row[1], row[2]
            if t == calc_unchecked.ALL:  # an "every target" entry (an unreadable filter, say): all of them
                r.failed, r.whole_at = r.failed or ("rule_failed", failed_words(why)), at
            elif unchecked_now(row, last_run):
                r.unchecked[t] = (at, failed_words(why))
        if r.targets is None and not r.failed:
            r.failed = ("filter_unreadable", "what it applies to can't be read (its targets filter doesn't read)")
        if last_error:  # caveat (v): a global last_error covers every target, with or without a row
            per = _per_target(last_error)
            if per is None:
                r.failed = r.failed or ("rule_failed", failed_words(last_error))
                r.whole_at = min((at for at, _w in r.unchecked.values()), default=None) or last_run
            else:
                for t, why in per.items():
                    r.unchecked.setdefault(t, (last_run, failed_words(why)))
        if not enabled:  # switched off after failing (its last_error kept): a failure, not a choice
            r.failed = ("switched_off_after_failure",
                        "switched off after failing: " + (r.failed[1] if r.failed else failed_words(last_error)))
        out.append(r)
    for rid, name, flt, enabled, pack, last_run, last_error, code in loop_rows:
        r = Rule(key=rid, name=name, pack_rule=pack, data_health=pack in calc_quality.HEALTH, off=not enabled,
                 targets=_targets(app, flt), last_ran=last_run, every_s=LOOP_EVERY_S,
                 kinds=rule_packs.kinds(pack, flt), flt=flt, code=code)
        if not r.off:
            if r.targets is None:
                r.failed = ("filter_unreadable", "what it applies to can't be read (its filter doesn't read)")
            elif last_error:
                r.failed, r.whole_at = ("rule_failed", failed_words(last_error)), last_run
        out.append(r)
    _CACHE["rules"] = (key, out)
    return out


def rules(app, now: float) -> list[Rule]:
    """Every rule, as of `now` (module docstring): `whole` says why it checked none of its targets as of now."""
    out = []
    loaded = _load(app)

    def fresh(x):  # its last recorded run vouches for `now`: inside its window, and not after it (a minute's slack)
        return x.last_ran is not None and now - window_s(x.every_s) <= x.last_ran <= now + 60

    hist = _span_now(app, [x.key for x in loaded if not x.off and not x.failed and not fresh(x)], now)
    for r in loaded:
        x = Rule(**r.__dict__)
        h = hist.get(x.key)  # its run history as of `now`: a clean run inside its window vouches for it too
        by_history = h is not None and h[2] is None and now <= h[1] + h[3]
        if x.off:
            pass
        elif x.failed:
            x.whole = x.failed
        elif fresh(x) or by_history:
            if x.behind:
                x.whole = ("catching_up", "catching up through its history: not judged up to now yet")
        elif h is not None and h[2] is not None and now <= h[1] + h[3]:
            x.whole, x.whole_at = ("rule_failed", failed_words(h[2])), h[0]
        else:
            last = max([v for v in (x.last_ran if x.last_ran is not None and x.last_ran <= now + 60 else None,
                                    h[1] if h else None) if v is not None], default=None)
            if last is not None:
                x.whole, x.whole_at = ("rule_stale", (f"last ran {span(now - last)} ago, older than its "
                                                      f"{span(window_s(x.every_s))} window")), last
            elif x.last_ran is not None:  # recorded later than the time judged: it never vouches for it
                x.whole = ("rule_never_ran", (f"no recorded run as of the time judged (its run is recorded "
                                              f"{span(x.last_ran - now)} later)"))
            else:
                x.whole = ("rule_never_ran", "no recorded run yet")
        out.append(x)
    return out


def _said(name: str, why: str, at: float | None, tz: str) -> str:
    from baler.single import findings as fx

    return f"{name}: {why}" + (f", since {fx.local(at, tz)}" if at else "")


def missed(app, uris, now: float, tz: str = "UTC", key: str | None = None, checks: list[Rule] | None = None) -> list[dict]:
    """Each rule (only `key`, if given) that applies to any of `uris` and could not check them as of now, as a
    reason: {"code": "rule_failed", "words": "Sensor flatlined: stopped, out of memory, since 2026-12-23 11:02 EST"}."""
    out = []
    for r in checks if checks is not None else rules(app, now):
        if key is not None and r.key != key:
            continue
        got = r.missed(uris)
        if got:
            out.append(reason(got[0], _said(r.name, got[1], got[2], tz)))
    return out


def _unit_uris(app, subject: str, eq: dict | None = None) -> set[str]:
    """The unit and its points; `eq` ({equip: its points}, read once for a list) spares a pass over every point."""
    from baler.single import findings as fx

    if eq is not None:
        return {subject} | set(eq.get(subject, ()))
    return {subject} | {u for u, (e, _s) in fx._point_map(app).items() if e == subject}


def finding_missed(app, f: dict, now: float, pre: dict | None = None) -> tuple[str, float | None, str] | None:
    """(why, since, code) when a rule finding's own rule could not check its unit (any of its points) as of now; None
    when it did. judgeable() asks: a finding whose rule didn't judge it now is not judged, whatever its state or
    any action on it, and a stored open fault on it is "not judged since ...", never "Fault now". A data item
    (#474 review H3) asks only whether its rule is there and on: one switched off or deleted checks nothing, so
    its open alarms say nothing of its points now. `pre`: what findings.judgeable read once for a whole list
    ({"rules": {key: [Rule]}, "eq": {equip: its points}, "tz": {site: zone}}), so a list costs no query per finding."""
    from baler.single import findings as fx

    if f.get("kind") not in ("rule", "data") or not f.get("rule_id") or f["rule_id"] == fx.NOT_REPORTING:
        return None
    site = f.get("site") or None
    tz = pre["tz"][site] if pre and site in pre["tz"] else fx.site_tz(app, site)
    mine = (pre["rules"].get(f["rule_id"], []) if pre else [r for r in rules(app, now) if r.key == f["rule_id"]])
    got: list = []
    if not mine:  # its rule is gone: nothing judges it now (a stored open fault is never "Fault now" for it)
        return (f"{f.get('title') or f['rule_id']}: deleted", f.get("last_seen"), "rule_deleted")
    if all(r.off for r in mine):  # switched off by a person: nothing judges it now
        at = max((r.last_ran for r in mine if r.last_ran is not None and r.last_ran <= now + 60),
                 default=None) or f.get("last_seen")
        return f"{mine[0].name}: switched off", at, "rule_switched_off"
    if f["kind"] == "data":
        return None
    uris = _unit_uris(app, f["subject"], pre["eq"] if pre else None)
    for r in mine:
        m = r.missed(uris)
        if m:
            got.append((_said(r.name, m[1], m[2], tz), m[2], m[0]))
    if not got:
        return None
    return "; ".join(w for w, _a, _c in got), min((a for _w, a, _c in got if a), default=None), got[0][2]


def reporting_check(app, now: float, pack_rule: str) -> tuple[bool, set[str], dict[str, tuple]]:
    """For point_status: (any such rule on, the targets they cover, {target: (rule, why, since) not checked as of
    now}); the caller says `since` in its point's site zone. A rule whose targets can't be told puts "*" in the
    second dict: no point it covers may be called judged."""
    on, covered, miss = False, set(), {}
    for r in rules(app, now):
        if r.pack_rule != pack_rule or r.off:
            continue
        on = True
        if r.targets is None:
            miss["*"] = (r.name, (r.whole or ("", "what it applies to can't be read"))[1], r.whole_at)
            continue
        covered |= r.targets
        for t in r.targets:
            got = r.missed({t})
            if got and t not in miss:
                miss[t] = (r.name, got[1], got[2])
    return on, covered, miss


def _his_markers(app) -> dict[str, frozenset]:
    """Every his point's markers ({point URI: markers}), cached until the graph changes: what rule_packs.can_run
    reads of a unit's points."""
    import openhay as oh

    from baler import haystack_api as ha

    key = ("m", id(app.store), app.store.generation)
    got = _CACHE.get("markers")
    if got and got[0] == key:
        return got[1]
    out: dict[str, frozenset] = {}
    try:
        for r in app.backend.read_filter("point and his", None):
            out[ha.ref_to_uri(r["id"].id)] = frozenset(k for k, v in r.items() if v is oh.MARKER)
    except Exception:  # no markers: every rule's sibling reads as missing, never as there
        log.warning("unit_health: point markers not readable", exc_info=True)
    _CACHE["markers"] = (key, out)
    return out


def last_words(app) -> dict[tuple[str, str], tuple]:
    """{(rule key, point URI): (judged, reason, detail)}: each enabled rule's last word on each of its points
    (alarms.judgement: "not judged: data too coarse", "no run status"), read once for a census."""
    from baler.single import alarms

    try:
        return {(j["rule_id"], j["point_uri"]): (j["judged"], j["reason"], j["detail"]) for j in alarms.judgement(app)}
    except Exception:  # unreadable: each rule's own run says whether it checked the unit
        log.warning("unit_health: rule_judgement not readable", exc_info=True)
        return {}


def checks_of(rec, uris: set, points, checks: list[Rule], markers: dict, words: dict,
              stuck: dict | None = None) -> list[dict]:
    """THE one answer (#466) to "which rules judge this unit, and which of them can run on it now": every rule
    about equipment of the unit's kind (Rule.kinds: rule_packs.kinds, a property of the rule; a rule with no kind,
    such as the sensor health pack, is about points and never makes a unit judged), each with its state:

        ran             it applies, and checked the unit as of now
        not_run         it applies and did not check it: code points_missing (rule_packs.can_run: a point it looks
                        at or reads beside it is missing), rule_could_not_judge (it ran and its last word on every
                        point of the unit it looks at was "not judged": data too coarse, no run status), or a
                        failure (RULE_CODES: Rule.missed, #403), or sensor_stuck (#474: it ran, and a point it
                        reads on the unit is stuck at one value, point_status.stuck: "sensor stuck: <point>";
                        its result on a value that can't be trusted is no check)
        not_applicable  an optional component the unit has no point for (a cooling-only VAV's reheat valve)
        off             switched off by a person: it does not apply (units() names it where its targets are)

    [{"rule", "key", "state", "code", "why"}]. `rec` the unit's record, `uris` it and its points, `points` its
    his points, `markers` _his_markers, `words` last_words, `stuck` point_status.stuck (uri: what it says)."""
    from baler.single import rule_packs

    out = []
    for c in checks:
        if not c.kinds or not any(k in rec for k in c.kinds):
            continue
        item = {"rule": c.name, "key": c.key}
        hit = None if c.targets is None else c.targets & uris
        if c.off:  # never counted; units() names it where its targets are, as before #466
            out.append({**item, "state": "off", "code": "rule_switched_off", "why": "switched off"})
            continue
        m = c.missed(uris) if hit is None else None  # what it applies to can't be read: its failure says so
        got = None if m else rule_packs.can_run(c.flt or "", c.code, [markers.get(p, ()) for p in points], bool(hit))
        if got and not got["runs"] and not got["missing"]:
            out.append({**item, "state": "not_applicable", "code": None, "why": got["why"]})
            continue
        if got and got["missing"]:
            out.append({**item, "state": "not_run", "code": "points_missing", "why": got["why"]})
            continue
        m = m or c.missed(uris)
        if m:
            out.append({**item, "state": "not_run", "code": m[0], "why": m[1], "since": m[2]})
            continue
        said = [words[(c.key, p)] for p in sorted(hit or ()) if (c.key, p) in words]
        if said and not any(j for j, _r, _d in said):
            out.append({**item, "state": "not_run", "code": "rule_could_not_judge",
                        "why": said[0][1] or "an input unknown", "detail": said[0][2]})
            continue
        held = sorted(p for p in _reads(c, hit, points, markers) if p in stuck) if stuck and uris & stuck.keys() \
            else []
        if held:
            out.append({**item, "state": "not_run", "code": "sensor_stuck",
                        "why": "sensor stuck: " + ", ".join(stuck[p].get("dis") or p for p in held)})
            continue
        out.append({**item, "state": "ran", "code": None, "why": None})
    return out


def _reads(c: Rule, hit: set | None, points, markers: dict) -> set:
    """Every point of the unit a check reads (#474 review H1): its targets, and each point its code reads beside
    them with sib() (rule_packs.sibs_read: a mixed air check reading the return air, a coil check its valve), as
    the rule engine finds a sibling (the same unit's point whose markers match the filter)."""
    from baler.single import rule_packs
    from baler.single.tagbase import matches

    out = set(hit or ())
    for f in rule_packs.sibs_read(c.code):
        out |= {p for p in points if matches(set(markers.get(p, ())), f)}
    return out


def _no_check_words(checks: list[Rule], uris: set) -> str:
    """Why no check applies to a unit: none at all, or rules that read its points but name no kind of equipment."""
    kindless = sorted({c.name for c in checks if not c.kinds and not c.off and not c.data_health and c.targets
                       and c.targets & uris})
    if not kindless:
        return "Not judged: no rule checks it"
    n = len(kindless)
    return (f"Not judged: no check for this kind of equipment. {n} rule{'s' if n != 1 else ''} "
            f"read{'s' if n == 1 else ''} its points ({', '.join(kindless)}) but "
            f"{'does' if n == 1 else 'do'} not say what kind of equipment {'it checks' if n == 1 else 'they check'}; "
            "add the kind to the rule or switch on a rule pack")


def not_checked_words(items: list[dict]) -> str:
    """The checks that could not run, grouped by why: "AHU fan speed hunting, AHU duct static hunting: data too
    coarse; AHU discharge air off setpoint: insufficient points (discharge air temp sp)"."""
    by: dict[str, list[str]] = {}
    for x in items:
        by.setdefault(x["why"], []).append(x["rule"])
    return "; ".join(f"{', '.join(names)}: {why}" for why, names in by.items())


def _of(checks: list[dict]) -> tuple[int, int, list[dict]]:
    """(checks that ran, checks that apply, the ones that apply and did not run apart from failures: those are
    the unit's reasons already, from missed())."""
    ran = sum(1 for x in checks if x["state"] == "ran")
    of = sum(1 for x in checks if x["state"] in ("ran", "not_run"))
    return ran, of, [x for x in checks if x["state"] == "not_run" and x["code"] not in RULE_CODES]


def stuck_points(app, now: float) -> dict:
    """point_status.stuck as of `now` (#474: the one answer to "is this sensor stuck"); unreadable: none, said."""
    from baler.single import point_status

    try:
        return point_status.stuck(app, now)
    except Exception:  # a unit's other checks still say what they can
        log.warning("unit_health: stuck sensors not readable", exc_info=True)
        return {}


def estate(app, now: float) -> dict:
    """The whole-estate inputs of units(), read once for a request that asks about many sites (GET /faults, a
    dashboard's caveat): every site's findings, the reporting census, the rules, the points' markers and each
    rule's last word."""
    from baler.scope import EVERYTHING
    from baler.single import alarms
    from baler.single import findings as fx

    try:
        said = alarms.judgement(app)
    except Exception:  # unreadable: each rule's own run says whether it checked the unit
        log.warning("unit_health: rule_judgement not readable", exc_info=True)
        said = []
    return {"findings": fx.listing(app, EVERYTHING, None, "all", now, closed_since=now, costed=False),
            "rep": fx.reporting(app, now),
            "checks": rules(app, now), "markers": _his_markers(app), "judgement": said, "stuck": stuck_points(app, now),
            "words": {(j["rule_id"], j["point_uri"]): (j["judged"], j["reason"], j["detail"]) for j in said}}


def units(app, site: str, findings: list[dict], rep: dict, now: float, tz: str, ctx: dict | None = None) -> list[dict]:
    """Every unit of the site in exactly one state (STATES), with its words: what Today's census, header and
    Every unit, the export's not-judged sheet and the API say. Each also says whether it was fully checked: every
    check for its kind that applies ran (#466), whatever its state. `ctx`: estate(), when the caller has it."""
    from baler import haystack_api as ha
    from baler import hisquery as _hq  # record ids into filters: _hq.ref
    from baler.single import findings as fx
    from baler.single import findings_morning as fm

    try:
        equips = app.backend.read_filter(f"equip and siteRef=={_hq.ref(ha.uri_to_ref(site))}", None)
    except Exception:  # noqa: BLE001
        equips = []
    pts: dict[str, list[str]] = {}
    for u, (e, s) in rep["map"].items():
        if e and s == site:
            pts.setdefault(e, []).append(u)
    checks = ctx["checks"] if ctx else rules(app, now)
    markers, words = (ctx["markers"], ctx["words"]) if ctx else (_his_markers(app), last_words(app))
    stuck = ctx["stuck"] if ctx and "stuck" in ctx else stuck_points(app, now)
    nj: dict[str, list[dict]] = {}
    site_wide: list[dict] = []  # one that names no unit (a source that raised): every unit of the site
    for x in fm.not_judged(app, site, now):  # the other sources of "not judged" (a rule's time not judged, ...)
        got = reason(x.get("code") or "other_source", x["reason"])
        if x.get("equip"):
            nj.setdefault(x["equip"], []).append(got)
        else:
            site_wide.append(got)
    open_by, by_hand = {}, {}
    for f in findings:
        if f["kind"] == "manual" and f["state"] not in fx.CLOSED:
            by_hand.setdefault(f["subject"], []).append((f["ref"], fx.WORDS[f["state"]].lower()))
        elif f["kind"] != "data" and f["state"] not in fx.CLOSED and f["subject"].startswith("urn:"):
            open_by.setdefault(f["subject"], []).append(f)
    # #469: what a person decided on a unit's findings: closed as won't fix with its fault on now (never "Healthy"
    # then: the decision is said instead), and snoozed until when
    accepted = fx.accepted_units(app, site, now)
    out = []
    for r in equips:
        e = ha.ref_to_uri(r["id"].id)
        mine = pts.get(e, [])
        uris = {e, *mine}
        stale = [u for u in mine if u in rep["stale"]]
        miss = missed(app, uris, now, tz, checks=checks)  # the rules that could not check it now (#403), any state
        last = max((rep["last"].get(u) or 0 for u in mine), default=0) or None
        hand = by_hand.get(e, [])
        cov = checks_of(r, uris, mine, checks, markers, words, stuck)
        ran, of, short = _of(cov)
        off = sorted({c.name for c in checks if c.off and c.targets and c.targets & uris})
        reasons: list[dict] = []
        unjudged = False
        partly = ""  # what a unit judged on some of its checks says of the rest
        said: set = set()  # a fault earlier: what its findings say of history (#396)
        if "outOfService" in r:
            st, why = "out_of_service", "Out of service"
        elif not mine:
            st, why = "not_judged", "Not judged: it has no trended points"
            reasons = [reason("no_trended_points", "it has no trended points")]
        elif len(stale) == len(mine):
            st = "not_reporting"
            why = (f"Not reporting since {fx.local(last, tz)}" if last else "Not reporting: no readings stored")
            reasons = [reason("not_reporting", why)]
        else:
            # judgeable() (through public()), both verdicts: "Fault now" when one of its findings may say it (marked
            # partial when it is); data that stopped means "not now" is not known
            mine_open = open_by.get(e, [])
            on = sorted((f for f in mine_open if f["judgeable"].get("on")), key=lambda f: not f["judgeable"]["ok"])
            denied = [f for f in mine_open if not f["judgeable"]["ok"]]
            if stale:
                reasons.append(reason("not_reporting", f"{len(stale)} of its {len(mine)} points not reporting"))
            reasons += nj.get(e, []) + site_wide
            reasons += miss
            if short:  # #466: the checks for its kind that could not run, named: never read as checked
                partly = f"on {ran} of {of} checks; not checked: {not_checked_words(short)}"
            own = (f"none of its {of} own check{'s' if of != 1 else ''} can run: {not_checked_words(short)}"
                   if of and not ran else partly)  # what its words add to a finding: what its own checks could do
            # main's states and precedence stand (#403, #396); #466 changes only what main called healthy
            judged_by = [c for c in checks if not c.off and not c.data_health and c.targets and c.targets & uris]
            unjudged = bool(reasons or denied)  # anything on it that could not be judged: never fully checked
            if on:  # a fault found is a fault
                j = on[0]["judgeable"]
                st, why = "fault", j.get("persists") or j["fault_now"]
                # a rule that failed on it is still said, as GET /faults says it (#403); its points not reporting
                # are in its fault's own words already ("1 of 2 points; ... not reporting"), as on main
                reasons = [x for x in reasons if x["code"] in RULE_CODES]
                if reasons:
                    why += " · not judged: " + "; ".join(x["words"] for x in reasons)
                why += f" · checked {own}" if own.startswith("on ") else f" · {own}" if own else ""
            elif denied:  # never "not now"
                word = "Fixed finding" if all(f["state"] == "fixed" for f in denied) else "Open finding"
                reasons.insert(0, reason("finding_not_judged", f"{word}, " + denied[0]["judgeable"]["words"]))
                reasons += [reason(x["code"], f"{x['rule']}: {x['why']}") for x in short]
                st, why = "not_judged", "; ".join(x["words"] for x in reasons)
            elif reasons:
                reasons += [reason(x["code"], f"{x['rule']}: {x['why']}") for x in short]
                st, why = "not_judged", "Not judged: " + "; ".join(x["words"] for x in reasons)
            elif not judged_by:
                st, why = "not_judged", "Not judged: no rule checks it"
                reasons = [reason("no_rule_checks", "no rule checks it")]
            elif mine_open:  # every rule ran, nothing now: a fault earlier (found in history: fx.HISTORY, or a
                # rule pack's replay, fx.REPLAYED, in the words its findings say); what its own checks could do
                said = {f.get("from_history") for f in mine_open}
                st, why = "fault_earlier", "Fault earlier, not now" + (
                    f" ({next(iter(said))})" if len(said) == 1 and None not in said else
                    " (found in past readings)" if None not in said else "")  # #389: as fx.HISTORY says it
                why += f" · checked {own}" if own.startswith("on ") else f" · {own}" if own else ""
            elif hand:
                st = "open_finding"
                why = "; ".join(f"Open finding {ref}, raised by hand ({w}; no rule judges it)" for ref, w in hand)
                why += f" · checked {own}" if own.startswith("on ") else f" · {own}" if own else ""
            # what main called healthy: #466 says how much of it was checked
            elif not of:
                st, why = "not_judged", _no_check_words(checks, uris)
                reasons = [reason("no_rule_checks", why.removeprefix("Not judged: "))]
            elif not ran:  # rules apply to its kind and none of them can run on it
                reasons = [reason(x["code"], f"{x['rule']}: {x['why']}") for x in short]
                st = "not_judged"
                why = (f"Not judged: none of its {of} check{'s' if of != 1 else ''} can run: "
                       f"{not_checked_words(short)}")
            elif partly:  # no fault on the checks that ran; the others named: never "Healthy" alone
                st, why = "partly_checked", f"Healthy {partly}"
            else:
                st, why = "healthy", "Healthy"
            if mine_open and not on and not denied and st not in ("fault_earlier",):  # the earlier fault, still said
                why += " · fault earlier, not now"
        # "on now" only on judgeable()'s positive verdict; one that can't be judged now says so, never "on" or
        # "Healthy"; one judged not on says nothing (the unit's own state says it)
        took = [d for d in accepted.get(e, []) if d["on"]]
        unsure = [d for d in accepted.get(e, []) if d["not_judged"]]
        said_took = [d["line"] + (fx.FLAGS if d.get("set_aside") else ", its fault on now") for d in took]
        said_took += [f"{d['line']}; {d['not_judged']}" for d in unsure]
        if took and st in ("healthy", "partly_checked"):  # its only problem now is one a person closed: own count
            st = "accepted"
            why = "; ".join(f"{w[:1].upper()}{w[1:]}" for w in said_took) + (f" · checked {partly}" if partly else "")
        elif unsure and st in ("healthy", "partly_checked"):  # never "Healthy" beside a fault not judged now
            reasons += [reason("finding_not_judged", f"Won't-fix finding {d['ref']}, {d['not_judged']}")
                        for d in unsure]
            st, why = "not_judged", "Not judged: " + "; ".join(said_took)
        elif said_took:
            why += " · " + "; ".join(said_took)
        snoozed = [f for f in open_by.get(e, []) if f.get("snoozed")]
        if snoozed:
            why += " · " + "; ".join(f"{f['ref']} snoozed until {f['snooze_local']}" for f in snoozed)
        if hand and st not in ("open_finding",):
            why += " · raised by hand: " + ", ".join(f"{ref} ({w}; no rule judges it)" for ref, w in hand)
        if off and st not in ("out_of_service",):
            why += " · not checked by " + ", ".join(f"{n} (switched off)" for n in off)
        nc = ([reason(x["code"], f"{x['rule']}: {x['why']}") for x in short]
              if partly and st not in ("not_judged", "not_reporting") else [])
        out.append({"equip": e, "dis": str(r.get("dis") or e), "state": st, "words": why, "last": last,
                    # every not-judged reason it has, in any state (a fault now beside a failure says both)
                    "fault": st == "fault", "reasons": reasons,
                    # #466: how many of the checks for its kind ran, and the ones that could not (partly checked)
                    "checked": ran, "of": of, "not_checked": nc, "missed": miss,
                    # every check for its kind that applies ran, now: the only thing "judged" means in a total
                    # and nothing it has could not be judged (no stale point, no failure, no finding unjudgeable)
                    "fully_checked": bool(of and ran == of and not reasons and not unjudged and st not in (
                        "not_judged", "not_reporting", "out_of_service")),
                    "checks": [{k: x.get(k) for k in ("rule", "key", "state", "code", "why", "detail")} for x in cov],
                    "went_quiet": bool(st == "not_reporting" and last),
                    # a fault earlier known only from stored history (#396): the census says how many
                    "from_history": bool(st == "fault_earlier" and said and None not in said),
                    "by_hand": [ref for ref, _w in hand],
                    "accepted": [d["ref"] for d in took]})
    return sorted(out, key=lambda x: x["dis"].lower())


def site_units(app, site: str, now: float, ctx: dict | None = None) -> list[dict]:
    """units() for one site, read the way every surface but Today reads it (Today passes the findings it lists
    anyway): the site's findings, its reporting and its zone (#466: the one answer, not a second census). `ctx`:
    estate(), read once for a request about many sites."""
    from baler.single import findings as fx

    ctx = ctx or estate(app, now)
    return units(app, site, ctx["findings"], ctx["rep"], now, fx.site_tz(app, site), ctx)


def caveat(app, sites, equips, now: float) -> dict | None:
    """For a figure that only counts what rules found (a dashboard's open alarms, its fault hours): how many units in
    scope (`sites`, `equips`: URIs or refs; empty: every site, every unit) are not judged now, and why, by REASONS
    code, and how many of the rest were checked on only some of their checks (not fully checked, #466). None when
    every one is fully checked. {"not_judged", "not_fully_checked", "of", "by": {code: units}, "words"}."""
    from baler import haystack_api as ha
    from baler.single import access

    def to_uri(x):
        return str(x) if str(x).startswith("urn:") else ha.ref_to_uri(str(x))

    want = [to_uri(s) for s in sites] if sites else [s["uri"] for s in access.all_sites(app)]
    only = {to_uri(e) for e in equips} if equips else None
    of, bad, part, by = 0, 0, 0, {}
    ctx = estate(app, now)
    for site in want:
        for u in site_units(app, site, now, ctx):
            if only is not None and u["equip"] not in only:
                continue
            of += 1
            # judged on some of its checks only (partly checked, or a finding beside checks that could not run)
            part += not u["fully_checked"] and u["state"] not in ("not_judged", "not_reporting", "out_of_service")
            if u["state"] in ("not_judged", "not_reporting"):
                bad += 1
                for c in dict.fromkeys(x["code"] for x in u["reasons"]) or ["not_reporting"]:
                    by[c] = by.get(c, 0) + 1
    if not bad and not part:
        return None
    unit = f"unit{'s' if of != 1 else ''}"
    why = "; ".join(f"{re.sub(r'^(its|it) ', '', CAUSE[c])}: {n}" for c, n in sorted(by.items(), key=lambda x: -x[1]))
    words = (f"{bad} of {of} {unit} in scope not judged ({why})" if bad else "") + (
        f"{'; ' if bad else ''}{part} of {of} {unit} in scope checked on only some of their checks" if part else "")
    return {"not_judged": bad, "not_fully_checked": part, "of": of, "by": by,
            "words": f"{words}: what rules would have found on them is missing here"}
