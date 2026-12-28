"""When a fault began, how long it ran and how often: the one answer every page gives (#475), and the window a
chart of its most recent period covers (#470).

A fault's start is when its condition began. Whether a period's stored start is that, or only when it was found,
is decided ONCE, when the period is stored, and kept on its row (alarms.start_known, alarms.opened_why); a read
never decides it again, so deleting run history or old readings later changes nothing that is said:

- a period a replay found in stored history (alarms.backfill), or a periods calc judged from the readings, began
  where it is stored, unless it was already on where its replay began (REPLAY_START) or where the readings it was
  judged from begin (EDGE: its point's, or for a calc the inputs it read on its equipment): then it began then or
  before, and only that it was found on then is known;
- a live period the rules loop opened (decide_live) began where it opened only if the rule's CURRENT code had run
  clean just before and judged that point (its last run after anything that changes its verdict: created, code,
  filter, form, lookback, switched on, moved: rules.verdict_at); the first run of a rule as it is now (switched on,
  saved and "Run now", edited) finds a fault, it does not see it begin. It may also go on from a period it
  continues (a split) or from the replayed period it runs into (findings joins them, #396): its fault began there;
- a controller's alarm began when the controller says; a connection's when it was found down.

Periods stored before this are decided once at start-up (fill), by the rule `decide` states.

Where only the moment it was found is known, every page says "found <time>", never "since <time>" (words).

A finding's periods are its occurrence rows (findings.finding_occurrences: one per fault period, with those
folded into it), its hours and its earlier periods are fault history's for the same rule, equipment and range
(faults.summarize's merge and count), so the two never disagree.

The chart of a finding covers its most recent period (chart_window), whatever its date: frozen with a new
finding's evidence, and drawn from the stored readings (never frozen, and said so) beside evidence frozen before
over another week.
"""

from __future__ import annotations

import logging

from baler.single import connector_alarms as _ca
from baler.single import fault_validity as _fv

log = logging.getLogger(__name__)

MARGIN_MIN_S = 3 * 3600.0  # a chart shows at least this much either side of the period
MARGIN_SHARE = 0.25  # or a quarter of the period's length, whichever is longer
WINDOW_MAX_S = 7 * 86400.0  # and covers at most seven days (findings.MAX_WINDOW): a longer one shows its end


# ------------------------------------------------------------------ the words

def words(start: float | None, known: bool, tz: str) -> str | None:
    """"since <time>" where the start is when the condition began, else "found <time>" (the shared formatter)."""
    from baler.single.findings import local

    if start is None:
        return None
    return f"{'since' if known else 'found'} {local(start, tz)}"


def hours_text(h: float | None) -> str:
    if h is None:
        return "hours not known"
    return f"{h:.1f} h" if h < 10 else f"{h:.0f} h"


def times(n: int) -> str:
    return f"{n} time{'' if n == 1 else 's'}"


# ------------------------------------------------------------------ whether a stored start is when it began
#
# Decided ONCE for each period, when it is stored (or, for one stored before this, when Baler first starts with
# it: fill), and stored on its row: alarms.start_known (1: "since", 0: "found") and alarms.opened_why (the reason).
# A read never decides it again: deleting readings or run history later changes nothing that was said.

ROW = "a.id, a.rule_id, a.point_uri, a.opened_at, a.backfilled, a.calc_id, a.continues, a.opened_why, a.start_known"

# the reasons stored in alarms.opened_why
REPLAY_START = "replay start: already on where its replay began (it began then or earlier)"
EDGE = "found where the readings it was judged from begin: it may have begun before them"
REPLAYED = "began where a replay of the stored readings found it"
CALC = "began where its calc found it in the readings"
CONTINUES = _fv.CONTINUES_WHY  # a split (fault_validity._continue writes it)
CONTROLLER = "the controller's own time"
CONNECTOR = _ca.CONNECTOR_WHY  # a connection down (connector_alarms.evaluate writes it)
RAN_CLEAN = "its rule's current code had judged this point clean just before"
FIRST_RUN = "the first run of its rule's current code on this point: found, not seen to begin"
UNCHANGED = "stored before run history was kept: its rule ran, unchanged, since well before it opened"
NO_RULE = "its rule is gone: when it began can't be told"

HISTORY_EDGE_S = 2 * 3600.0  # a period judged from readings that begins this close to where they begin
# may have begun before them (a rule holds a condition for up to an hour or so before it is a fault)
RAN_BEFORE_S = 45.0  # a rule run this long before a live alarm opened: not the run that opened it
UNCHANGED_RUNS = 2  # a rule unchanged this many passes of the rules loop before a period opened (fill)


def _loop_every() -> float:
    from baler.single import unit_health

    return unit_health.LOOP_EVERY_S


def _window() -> float:
    from baler.single import unit_health

    return unit_health.window_s(None)


def changed_at(conn, rule_id: str) -> tuple | None:
    """(when the rule's verdict last changed, its row exists): created, its code edited or upgraded by its pack,
    its filter, form, lookback, switched on or moved (rules.verdict_at, the rules_verdict_changed trigger)."""
    got = conn.execute("SELECT created_at, code_edited_at, pack_upgraded_at, verdict_at FROM rules WHERE id = ?",
                       (rule_id,)).fetchone()
    if got is None:
        return None
    return (max(x or 0 for x in got),)


def prior(conn, rule_id: str) -> dict:
    """What the rules loop knew of `rule_id` BEFORE this run (read by alarms.apply before it records this run):
    its last run and error, when its verdict last changed, and its last word on each point (rule_judgement)."""
    got = conn.execute("SELECT last_run_at, last_error FROM rules WHERE id = ?", (rule_id,)).fetchone()
    ch = changed_at(conn, rule_id)
    return {"last_run": got[0] if got else None, "error": got[1] if got else "no rule",
            "changed": ch[0] if ch else None,
            "points": {u: (j, at) for u, j, at in conn.execute(
                "SELECT point_uri, judged, at FROM rule_judgement WHERE rule_id = ?", (rule_id,))}}


def decide_live(conn, opened: list[tuple[int, str]], before: dict, now: float) -> None:
    """Store the answer for periods the rules loop opened at `now` ([(alarm id, point)]): "since" only where the
    rule's CURRENT code (nothing that changes its verdict changed since, changed_at) had run clean just before,
    and had judged that point then (rule_judgement; a point it never judged, newly a target, is found)."""
    last, ch = before["last_run"], before["changed"]
    ran = (before["error"] is None and last is not None and ch is not None and last >= ch
           and now - _window() <= last <= now - RAN_BEFORE_S)
    for aid, uri in opened:
        j = before["points"].get(uri)
        ok = ran and (not before["points"] or (j is not None and j[0] == 1 and j[1] >= ch))
        _store(conn, aid, ok, RAN_CLEAN if ok else FIRST_RUN)


def _store(conn, aid: int, ok: bool, why: str) -> None:
    conn.execute("UPDATE alarms SET start_known = ?, opened_why = ? WHERE id = ? AND start_known IS NULL",
                 (1 if ok else 0, why, aid))


def _first(conn, uris, cache: dict, opened: float) -> float | None:
    """The latest of these points' first stored readings (s) at or before `opened`: where the readings a period
    that began then was judged from begin (a point whose readings begin later was not read then)."""
    out = None
    for u in uris:
        if u not in cache:
            got = conn.execute("SELECT first_ts FROM points WHERE uri = ?", (u,)).fetchone()
            cache[u] = got[0] / 1000 if got and got[0] is not None else None
        if cache[u] is None or cache[u] > opened:
            continue
        out = cache[u] if out is None else max(out, cache[u])
    return out


def _calc_inputs(app, conn, cid: int, uri: str, cache: dict) -> list[str]:
    """The points a periods calc's judgement of `uri` reads: those of the calc's recorded reads
    (calc_read_points) on the same equipment as `uri`, and `uri` itself."""
    from baler.single import findings as fx

    key = ("calc", cid)
    if key not in cache:
        cache[key] = [u for (u,) in conn.execute(
            "SELECT DISTINCT uri FROM calc_read_points WHERE calc_id = ? AND ident LIKE 'live:%'", (cid,))]
    pm = fx._point_map(app) if app is not None else {}
    eq = (pm.get(uri) or (None, None))[0]
    return [uri] + [u for u in cache[key] if eq is not None and (pm.get(u) or (None, None))[0] == eq]


def decide(app, conn, where: str = "1", args: tuple = ()) -> dict[str, int]:
    """Decide and store the answer for every period matching `where` that has none yet; {reason: how many}.
    Used where a period is stored without the rules loop's knowledge of its run (a replay, a periods calc, a
    split), and once for the periods stored before this (fill): never for one that has its answer."""
    from baler.bacnet_alarms import RULE_ID as CTRL

    rows = conn.execute(f"SELECT {ROW} FROM alarms a INDEXED BY alarms_undecided WHERE a.start_known IS NULL AND "
                        f"({where})", args).fetchall()
    firsts: dict = {}
    rules: dict = {}
    out: dict[str, int] = {}
    loop, w = _loop_every(), _window()
    for aid, rid, uri, opened, bf, calc, cont, why, _k in rows:
        if why == REPLAY_START:
            ok, why = False, REPLAY_START
        elif cont is not None:
            ok, why = True, CONTINUES
        elif rid == CTRL:
            ok, why = True, CONTROLLER
        elif rid.startswith(_ca.RULE_PREFIX):
            ok, why = True, CONNECTOR
        elif calc is not None or rid.startswith("calc:"):
            cid = calc if calc is not None else int(rid[5:]) if rid[5:].isdigit() else None
            ins = _calc_inputs(app, conn, cid, uri, firsts) if cid is not None else [uri]
            edge = _first(conn, ins, firsts, opened)
            ok = edge is not None and opened - edge > HISTORY_EDGE_S
            why = CALC if ok else EDGE
        elif bf:
            edge = _first(conn, [uri], firsts, opened)
            ok = edge is not None and opened - edge > HISTORY_EDGE_S
            why = REPLAYED if ok else EDGE
        else:  # opened by the rules loop, its run not known here (stored before this, or by another path)
            if rid not in rules:
                rules[rid] = changed_at(conn, rid)
            ch = rules[rid]
            if ch is None:
                ok, why = False, NO_RULE
            elif conn.execute("SELECT 1 FROM rule_runs WHERE key = ? AND target = '*' AND data = 0 AND start < ? "
                              "LIMIT 1", (rid, opened)).fetchone():
                # its run history: a clean span reaching it, and the code unchanged for two passes before it
                ok = ch[0] <= opened - UNCHANGED_RUNS * loop and conn.execute(
                    "SELECT 1 FROM rule_runs WHERE key = ? AND target = '*' AND data = 0 AND error IS NULL AND "
                    "start <= ? AND end >= ? LIMIT 1", (rid, opened - RAN_BEFORE_S, opened - w)).fetchone() is not None
                why = RAN_CLEAN if ok else FIRST_RUN
            else:  # no run history before it (kept since #403): the rule switched on, unchanged, well before
                ok = ch[0] <= opened - UNCHANGED_RUNS * loop
                why = UNCHANGED if ok else FIRST_RUN
        _store(conn, aid, ok, why)
        out[why] = out.get(why, 0) + 1
    return out


def fill(app) -> dict[str, int]:
    """Once at start-up (App), after every column exists: the answer for each period stored before it was kept
    (and any stored by a path that did not decide it). Idempotent: only periods with none are decided."""
    with app.pool.connection() as conn, conn.transaction():
        return decide(app, conn)


def known(conn, rows: list[tuple]) -> dict[int, bool]:
    """{alarm id: whether its opened_at is when its condition began} for rows of ROW: the stored answer. One with
    none yet (stored by a path that decides nothing, until findings.sync or the next start decides it) is "found"."""
    return {r[0]: r[8] == 1 for r in rows}


def _row_at(conn, rule_ids, point: str, t: float) -> tuple | None:
    """The stored period of one of these rules on `point` that opened at `t`, if any (ROW)."""
    rids = sorted({r for r in rule_ids if r})
    if not rids:
        return None
    return conn.execute(f"SELECT {ROW} FROM alarms a WHERE a.point_uri = ? AND a.opened_at = ? AND a.rule_id IN "
                        f"({','.join('?' * len(rids))}) ORDER BY a.backfilled DESC, a.id LIMIT 1",
                        (point, t, *rids)).fetchone()


# ------------------------------------------------------------------ an alarm's fault

def _chain_start(app, conn, row: tuple, cache: dict) -> tuple:
    """The period `row` (ROW) goes on from, back to where its fault began: a period it continues (a split), the
    replayed period still on where its replay stopped that it runs into (findings._reach), and the replayed
    periods touching that one (findings.TOUCH_S). Returns the earliest (ROW)."""
    from baler.single import alarms
    from baler.single import findings as fx

    seen = {row[0]}
    for _ in range(200):
        _aid, rid, uri, opened, bf, _calc, cont, _why, _k = row
        prev = None
        if cont is not None:
            prev = conn.execute(f"SELECT {ROW} FROM alarms a WHERE a.id = ?", (cont,)).fetchone()
        if prev is None and not bf:
            for r in conn.execute(f"SELECT {ROW}, a.cleared_at FROM alarms a WHERE a.rule_id = ? AND a.point_uri = ? "
                                  "AND a.backfilled = 1 AND a.cleared_why = ? AND a.cleared_at <= ? AND "
                                  "a.cleared_at >= ? ORDER BY a.cleared_at DESC",
                                  (rid, uri, alarms.REPLAY_END, opened, opened - 7 * 86400)):
                site = (fx._point_map(app).get(uri) or (None, None))[1] or ""
                if opened <= fx._reach(app, rid, r[9], True, cache, site):
                    prev = r[:9]
                    break
        if prev is None and bf:
            prev = conn.execute(f"SELECT {ROW} FROM alarms a WHERE a.rule_id = ? AND a.point_uri = ? AND "
                                "a.backfilled = 1 AND a.opened_at < ? AND a.cleared_at >= ? ORDER BY a.opened_at "
                                "LIMIT 1", (rid, uri, opened, opened - fx.TOUCH_S)).fetchone()
        if prev is None or prev[0] in seen:
            return row
        seen.add(prev[0])
        row = prev
    return row


def alarm_starts(app, ids: list[int]) -> dict[int, tuple[float, bool]]:
    """{alarm id: (when its fault began, whether that is known)}: a period a finding holds has its finding's
    period's start (the same fault, the same words); any other, the start of the periods it goes on from."""
    out: dict[int, tuple[float, bool]] = {}
    ids = [i for i in ids if i is not None]
    if not ids:
        return out
    cache: dict = {}
    with app.pool.connection() as conn:
        held = {}
        for i in range(0, len(ids), 500):
            part = ids[i:i + 500]
            for aid, fid, root in conn.execute(
                    f"SELECT alarm_id, finding_id, coalesce(folded_into, alarm_id) FROM finding_occurrences WHERE "
                    f"alarm_id IN ({','.join('?' * len(part))}) ORDER BY finding_id", part):
                held.setdefault(aid, (fid, root))
        # each holding finding's occurrences and their alarms' rows, read for all of them at once (the same rows
        # _occ_rows and _group_start read one period at a time: #472 review H4, the Alarms page's cost)
        fids = sorted({fid for fid, _root in held.values()})
        by_key: dict[tuple, list] = {}  # (finding, alarm id) and (finding, folded into): _occ_rows' two matches
        for i in range(0, len(fids), 500):
            part = fids[i:i + 500]
            for o in conn.execute(_OCC + f" IN ({','.join('?' * len(part))})", part):
                by_key.setdefault((o[10], "a", o[0]), []).append(o)
                if o[4] is not None and o[4] != o[0]:
                    by_key.setdefault((o[10], "f", o[4]), []).append(o)
        occs = {k: by_key.get((k[0], "a", k[1]), []) + by_key.get((k[0], "f", k[1]), []) for k in set(held.values())}
        # the alarm rows _group_start reads: each period's own row where it opened at the period's start
        firsts = {k: min(o[2] for o in occ) for k, occ in occs.items() if occ}
        need = sorted({o[6] for k, occ in occs.items() if occ for o in occ
                       if o[6] is not None and o[7] == o[2] == firsts[k]})
        rows_by_id: dict = {}
        for i in range(0, len(need), 500):
            part = need[i:i + 500]
            rows_by_id.update((r[0], r) for r in conn.execute(
                f"SELECT {ROW} FROM alarms a WHERE a.id IN ({','.join('?' * len(part))})", part))
        groups = {k: _group_start(conn, occ, None, rows_by_id) if occ else None for k, occ in occs.items()}
        for aid, k in held.items():
            if groups[k]:
                out[aid] = groups[k]
        rest = [i for i in ids if i not in out]
        rows = []
        for i in range(0, len(rest), 500):
            part = rest[i:i + 500]
            rows += conn.execute(f"SELECT {ROW} FROM alarms a WHERE a.id IN ({','.join('?' * len(part))})",
                                 part).fetchall()
        firsts = {r[0]: _chain_start(app, conn, r, cache) for r in rows}
        ok = known(conn, list({f[0]: f for f in firsts.values()}.values()))
        for aid, f in firsts.items():
            out[aid] = (f[3], ok[f[0]])
    return out


# ------------------------------------------------------------------ a finding's periods

_OCC = ("SELECT o.alarm_id, o.point_uri, o.opened_at, o.ended, o.folded_into, o.counted, a.id, a.opened_at, "
        "a.cleared_at, a.rule_id, o.finding_id FROM finding_occurrences o LEFT JOIN alarms a ON a.id = o.alarm_id "
        "WHERE o.finding_id")


def _occ_rows(conn, fid: int, root: int | None = None) -> list[tuple]:
    if root is None:
        return conn.execute(_OCC + " = ?", (fid,)).fetchall()
    return conn.execute(_OCC + " = ? AND (o.alarm_id = ? OR o.folded_into = ?)", (fid, root, root)).fetchall()


def _group_start(conn, occ: list[tuple], rule_id: str | None, rows_by_id: dict | None = None) -> tuple[float, bool]:
    """(start, known) of one fault period: its occurrence rows, the row it is and those folded into it. The
    answer is the one stored on the period's row (known)."""
    start = min(o[2] for o in occ)
    for o in occ:
        if o[2] != start:
            continue
        row = None
        if o[6] is not None and o[7] == start:
            row = (rows_by_id or {}).get(o[6]) or conn.execute(f"SELECT {ROW} FROM alarms a WHERE a.id = ?",
                                                                (o[6],)).fetchone()
        if row is None:  # its start moved back to a period found in history, or its alarm row was replaced
            row = _row_at(conn, (rule_id, o[9]), o[1], start)
        if row is not None and known(conn, [row])[row[0]]:
            return start, True
    return start, False


def _spans(rows: list[tuple], a: float, b: float) -> list[list[float]]:
    from baler.single import faults

    return faults._merge([(max(r[2], a), min(r[3] if r[3] is not None else b, b)) for r in rows
                          if min(r[3] if r[3] is not None else b, b) > max(r[2], a)])


def _hours(rows, a, b) -> float:
    return round(sum(y - x for x, y in _spans(rows, a, b)) / 3600, 3)


def _count(app, rows: list[tuple], a: float, b: float) -> int:
    """Fault history's count of these periods over a..b (faults._occurrences, point by point)."""
    from baler.single import faults

    by: dict = {}
    for aid, uri, o, c, bf, *_x in rows:
        x, y = max(o, a), min(c if c is not None else b, b)
        if y > x:
            by.setdefault(uri, []).append((x, y, bool(bf), aid))
    links = faults._continues(app, [p[3] for ps in by.values() for p in ps])
    return sum(faults._occurrences(ps, links)[0] for ps in by.values())


def _plain(f: dict) -> bool:
    from baler.single import findings as fx

    return f.get("kind") == "manual" or not f.get("rule_id") or f["rule_id"] == fx.NOT_REPORTING or not f.get("id")


def _by_equip(app) -> dict[str, list[str]]:
    from baler.single import findings as fx

    out: dict[str, list[str]] = {}
    for u, (e, _s) in fx._point_map(app).items():
        if e:
            out.setdefault(e, []).append(u)
    return out


def _periods(conn, f: dict, occ: list[tuple], rows_by_id: dict) -> list[dict]:
    groups: dict = {}
    for o in occ:
        groups.setdefault(o[4] if o[4] is not None else o[0], []).append(o)
    periods = []
    for root, rows in groups.items():
        start, ok = _group_start(conn, rows, f["rule_id"], rows_by_id)
        on = any(o[3] is None and o[6] is not None and o[8] is None for o in rows)
        end = None if on else max((o[3] if o[3] is not None else o[8] if o[6] is not None else o[2]) for o in rows)
        how = next((o[5] for o in rows if o[0] == root), rows[0][5])
        periods.append({"start": start, "end": end, "on": on, "start_known": ok,
                        "counted": how if how in ("counted", "recurrence", "silent") else "none",
                        "points": sorted({o[1] for o in rows}), "alarms": sorted(o[0] for o in rows)})
    periods.sort(key=lambda p: (p["start"], p["end"] if p["end"] is not None else 1e18))
    return periods


def _timeline(app, f: dict, now: float, tz: str, periods: list[dict], rows: list[tuple], full: bool) -> dict:
    """The answer from a finding's periods and the periods of its rules on its equipment (rows: id, point,
    opened, cleared, backfilled; those reaching its start, and with `full` every earlier one too)."""
    from baler.single import findings as fx

    base = {"tz": tz, "periods": [], "earlier": None, "hours": None, "count": f.get("occurrences") or 0,
            "end": None if f.get("occurring") else f.get("last_seen"), "on": bool(f.get("occurring"))}
    if not periods:  # a finding from before its occurrences were kept: when it was first seen, found then
        return {**base, "start": f["first_seen"], "start_known": False,
                "words": words(f["first_seen"], False, tz), "latest": None}
    for p in periods:
        p["hours"] = _hours(rows, p["start"], p["end"] if p["end"] is not None else now)
        p["start_local"] = fx.local(p["start"], tz)
        p["end_local"] = fx.local(p["end"], tz) if p["end"] is not None else None
        p["words"] = words(p["start"], p["start_known"], tz)
    first = periods[0]
    start = first["start"]
    counted = [p for p in periods if p["counted"] in ("counted", "recurrence")]
    count = len(counted) or f.get("occurrences") or len(periods)
    on = any(p["on"] for p in periods)
    end = None if on else max(p["end"] for p in periods)
    earlier = None
    before = [r for r in rows if r[2] < start] if full else []
    if before:  # the periods of the same fault before it (only on its own page: the list never reads them)
        since = min(r[2] for r in before)
        earlier = {"count": _count(app, before, since, start), "hours": _hours(before, since, start), "since": since,
                   "since_local": fx.local(since, tz)}
        earlier["words"] = f"{times(earlier['count'])}, {hours_text(earlier['hours'])} since {earlier['since_local']}"
        if not earlier["count"]:
            earlier = None
    latest = max(periods, key=lambda p: (p["end"] if p["end"] is not None else 1e18, p["start"]))
    return {**base, "start": start, "start_known": first["start_known"], "words": words(start, first["start_known"], tz),
            "end": end, "on": on, "count": count, "hours": _hours(rows, start, now), "periods": periods,
            "earlier": earlier, "latest": {k: latest[k] for k in ("start", "end", "on", "start_known")}}


def _plain_answer(app, f: dict, tz: str) -> dict:
    """Raised by hand (the person's "since") or a data item (when its points stopped): its own first seen."""
    return {"tz": tz, "periods": [], "earlier": None, "hours": None, "count": f.get("occurrences") or 0,
            "end": None if f.get("occurring") else f.get("last_seen"), "on": bool(f.get("occurring")),
            "start": f["first_seen"], "start_known": True, "words": words(f["first_seen"], True, tz), "latest": None}


def timelines(app, fs: list[dict], now: float, full: bool = False, hours: bool = True) -> dict[int, dict]:
    """{finding id: its answer} for many findings in a fixed number of queries (a list, Today): finding(), but the
    earlier periods (the finding's own page says them) only with `full`. hours False: whether it is on and when it
    last ended only (the same end as the full answer, from the same rows; no periods, start words or hours): what
    another page's row says beside a fault (#472: the Alarms list), never what a finding's own page says."""
    from baler.single import findings as fx

    out: dict[int, dict] = {}
    todo = []
    zones: dict = {}
    for f in fs:
        site = f.get("site") or None
        tz = zones[site] if site in zones else zones.setdefault(site, fx.site_tz(app, site))
        if _plain(f):
            out[f["id"]] = _plain_answer(app, f, tz) if f.get("id") else None
        else:
            todo.append((f, tz))
    if not todo:
        return out
    fids = [f["id"] for f, _tz in todo]
    occ: dict[int, list] = {}
    with app.pool.connection() as conn:
        if not hours:  # whether it is on and when it last ended only: the end _periods() and _timeline() give, from
            # the same rows (an occurrence's own end, else its alarm's clearing, else when it opened), summed up by
            # the database: one row per finding
            got = {}
            for i in range(0, len(fids), 500):
                part = fids[i:i + 500]
                for fid, on, end in conn.execute(
                        "SELECT o.finding_id, max(o.ended IS NULL AND a.id IS NOT NULL AND a.cleared_at IS NULL), "
                        "max(CASE WHEN o.ended IS NOT NULL THEN o.ended WHEN a.id IS NOT NULL THEN a.cleared_at ELSE "
                        "o.opened_at END) FROM finding_occurrences o LEFT JOIN alarms a ON a.id = o.alarm_id WHERE "
                        f"o.finding_id IN ({','.join('?' * len(part))}) GROUP BY o.finding_id", part):
                    got[fid] = (bool(on), None if on else end)
            for f, tz in todo:
                on, end = got.get(f["id"], (bool(f.get("occurring")), None if f.get("occurring") else f.get("last_seen")))
                out[f["id"]] = {"tz": tz, "periods": [], "earlier": None, "hours": None, "latest": None,
                                "count": f.get("occurrences") or 0, "on": on, "end": end, "start": f["first_seen"],
                                "start_known": False, "words": None}
            return out
        for i in range(0, len(fids), 500):
            part = fids[i:i + 500]
            for o in conn.execute(_OCC + f" IN ({','.join('?' * len(part))})", part):
                occ.setdefault(o[10], []).append(o)
        aids = sorted({o[6] for os_ in occ.values() for o in os_ if o[6] is not None})
        rows_by_id = {}
        for i in range(0, len(aids), 500):
            part = aids[i:i + 500]
            rows_by_id.update((r[0], r) for r in conn.execute(
                f"SELECT {ROW} FROM alarms a WHERE a.id IN ({','.join('?' * len(part))})", part))
        periods = {f["id"]: _periods(conn, f, occ.get(f["id"], []), rows_by_id) for f, _tz in todo}
        # the periods of each rule that reach the earliest start of its findings (alarms_rule), or all of them
        need: dict[str, float] = {}
        for f, _tz in todo:
            p = periods[f["id"]]
            t = p[0]["start"] if p and not full else -1e18
            for rid in {f["rule_id"]} | {o[9] for o in occ.get(f["id"], []) if o[9]}:
                need[rid] = min(need.get(rid, 1e18), t)
        eq = _by_equip(app)
        pts = {}
        for f, _tz in todo:
            pts[f["id"]] = set(eq.get(f["subject"], ())) | {o[1] for o in occ.get(f["id"], [])}
        by_rule: dict[str, list] = {}
        if not full:
            for rid, t in need.items():
                if not rid.startswith("connector:"):
                    by_rule[rid] = conn.execute(
                        "SELECT id, point_uri, opened_at, cleared_at, backfilled, rule_id FROM alarms INDEXED BY "
                        "alarms_rule WHERE rule_id = ? AND (cleared_at IS NULL OR cleared_at > ?)", (rid, t)).fetchall()
        else:  # every period of its rules on its equipment, earlier ones too (alarms_point)
            for f, _tz in todo:
                ps = sorted(pts[f["id"]])
                rids = sorted(r for r in {f["rule_id"]} | {o[9] for o in occ.get(f["id"], []) if o[9]}
                              if not r.startswith("connector:"))
                for i in range(0, len(ps), 400):
                    part = ps[i:i + 400]
                    for r in conn.execute(
                            f"SELECT id, point_uri, opened_at, cleared_at, backfilled, rule_id FROM alarms WHERE "
                            f"point_uri IN ({','.join('?' * len(part))}) AND rule_id IN ({','.join('?' * len(rids))})",
                            (*part, *rids)):
                        by_rule.setdefault(r[5], []).append(r)
    at: dict[tuple, list] = {}  # (rule, point): its periods
    for rid, rs in by_rule.items():
        for r in rs:
            if r[2] < now:
                at.setdefault((rid, r[1]), []).append(r)
    for f, tz in todo:
        mine = occ.get(f["id"], [])
        rids = {f["rule_id"]} | {o[9] for o in mine if o[9]}
        rows = [r for rid in rids for u in pts[f["id"]] for r in at.get((rid, u), ())]
        out[f["id"]] = _timeline(app, f, now, tz, periods[f["id"]], rows, full)
    return out


def alarm_ends(app, keys) -> dict[tuple, float | None]:
    """{(rule id, unit uri): when its fault last ended} for faults no finding holds (fault history's rows, #472
    review M3): the end _periods() gives a finding's period, read from the same alarms: the latest an alarm of
    the rule on one of the unit's points cleared; None while one is still open. One query for all."""
    keys = set(keys)
    if not keys:
        return {}
    eq = _by_equip(app)
    rids = sorted({k[0] for k in keys})
    got: dict[tuple, tuple] = {}
    with app.pool.connection() as conn:
        for i in range(0, len(rids), 400):
            part = rids[i:i + 400]
            for rid, uri, cleared, still in conn.execute(
                    "SELECT rule_id, point_uri, max(cleared_at), sum(cleared_at IS NULL) FROM alarms INDEXED BY "
                    f"alarms_rule WHERE rule_id IN ({','.join('?' * len(part))}) GROUP BY rule_id, point_uri", part):
                got[(rid, uri)] = (cleared, still)
    out = {}
    for rid, e in keys:
        mine = [got[(rid, u)] for u in {e, *eq.get(e, ())} if (rid, u) in got]
        out[(rid, e)] = None if not mine or any(s for _c, s in mine) else max(
            (c for c, _s in mine if c is not None), default=None)
    return out


def finding(app, f: dict, now: float, full: bool = True) -> dict:
    """A finding's start, end, periods, count and hours, and the periods of the same fault before it: what every
    page says of it. start_known False: only when it was found is known ("found"). Its hours, and the earlier
    periods' count and hours, are fault history's for the same rule, equipment and range."""
    from baler.single import findings as fx

    if _plain(f):
        return _plain_answer(app, f, fx.site_tz(app, f.get("site") or None))
    return timelines(app, [f], now, full)[f["id"]]


# ------------------------------------------------------------------ a fault not on now (#472)
#
# "Not happening now" said four different things: the fault stopped; the unit is off and the fault was on the last
# time it ran; the check cannot be judged now; the rule was changed after the fault was last seen. not_now() tells
# them apart, from stored facts read for a whole list at once (not_now_facts), and every page says its words.

STOPPED, UNIT_OFF, CANNOT_CHECK, RULE_CHANGED = "stopped", "unit_off", "cannot_check", "rule_changed"
NOT_NOW_STATES = (RULE_CHANGED, CANNOT_CHECK, UNIT_OFF, STOPPED)  # in precedence order
# a calc's audit actions that change what it finds, or whether it runs (calcs.audit_calc)
CALC_CHANGES = ("accept", "accept-override", "rollback", "switched-off", "disabled", "delete")
UNIT_OFF_SLACK_S = 900.0  # a unit "on" this long after the fault ended ran without it: the fault stopped
# alarms no Baler rule raised (a controller's own, bacnet_alarms.RULE_ID; a connection down,
# connector_alarms.RULE_PREFIX; commissioning's mirror, mirror.RULE_PREFIX): never "rule changed" or "deleted"
NOT_OUR_RULES = ("bacnet:alarm",)
NOT_OUR_PREFIXES = ("connector:", "cx:")
_STATUS: dict = {}  # {"k": ((store, generation), {equip uri: its run status point uri})}


def _off_word(v) -> float | None:
    """A run status reading as 1 (on), 0 (off) or None (unknown or neither), its common words read as the rules read
    them (running() is on at exactly 1)."""
    if isinstance(v, bool):
        return 1.0 if v else 0.0
    if isinstance(v, (int, float)):
        return 1.0 if v == 1 else 0.0 if v == 0 else None
    if isinstance(v, str):
        w = v.strip().lower()
        return 1.0 if w in ("on", "true", "run", "running", "start", "started", "active", "yes", "enabled", "1") \
            else 0.0 if w in ("off", "false", "stop", "stopped", "inactive", "no", "idle", "disabled", "0") else None
    return None


def _last_on(conn, uri: str, after: float, now: float) -> float | None:
    """When a run status point last read on (1, as running() reads it) between `after` and now (s), or None. Read
    back from now a day at a time, doubling: a unit that ran today costs one day's read, never the whole span."""
    import numpy as np

    from baler.single import history

    b, span = now, 86400.0
    while b > after:
        a = max(after, b - span)
        t, v = history.read_arrays(conn, uri, int(a * 1000), int(b * 1000) + 1)
        if len(t):
            if isinstance(v, np.ndarray):
                on = v if v.dtype == np.bool_ else (v == 1.0)
            else:
                on = np.array([_off_word(x) == 1.0 for x in v], bool)
            idx = np.nonzero(on)[0]
            if len(idx):
                return int(t[idx[-1]]) / 1000
        b, span = a, span * 2
    return None


def _helper_filters(name: str) -> tuple:
    """A tuple of filters the rules' frame helpers define (alarms.FRAME_HELPERS: FAN_STATUS, RUN_STATUS), read from
    that one text, so a unit is called off by the same points running() reads."""
    import ast
    import re

    from baler.single import alarms

    m = re.search(rf"^{name} = (\(.*?\))\n(?=\S)", alarms.FRAME_HELPERS, re.MULTILINE | re.DOTALL)
    return tuple(ast.literal_eval(m.group(1))) if m else ()


def run_status(app) -> dict[str, str]:
    """{equip uri: its run status point}: its own supply fan's (FAN_STATUS, most specific first), else its own run
    status (RUN_STATUS), else its air handler's (airRef, else ahuRef) fan status: the points the rules' running()
    reads (alarms.FRAME_HELPERS). Cached until the graph changes. An equip with none: nothing tells it is off."""
    from baler.single import findings as fx

    key = (id(app.store), app.store.generation)
    got = _STATUS.get("k")
    if got and got[0] == key:
        return got[1]
    own: dict[str, str] = {}
    fans: dict[str, str] = {}
    try:
        fan, run = _helper_filters("FAN_STATUS"), _helper_filters("RUN_STATUS")
        for flts, into in ((fan, fans), (fan + run, own)):
            for flt in flts:
                for r in app.backend.read_filter(f"({flt}) and his", None):
                    e = fx._ref_uri(r.get("equipRef"))
                    if e:
                        into.setdefault(e, fx._ref_uri(r.get("id")) or "")
        for tag in ("ahuRef", "airRef"):  # airRef last: it wins where both are set
            for r in app.backend.read_filter(f"equip and {tag}", None):
                e, a = fx._ref_uri(r.get("id")), fx._ref_uri(r.get(tag))
                if e and a and e not in own and a in fans:
                    own[e] = fans[a]
    except Exception:  # unreadable: nothing tells a unit is off (never guessed)
        log.warning("fault_dates: run status points not readable", exc_info=True)
        own = {}
    out = {e: p for e, p in own.items() if p}
    _STATUS["k"] = (key, out)
    return out


def not_now_facts(app, fs: list[dict], now: float, tls: dict | None = None) -> dict:
    """What not_now() decides from, for many findings in a fixed number of queries (a list, Today, the export):
    each finding's rule (whether it exists, is on, when what it finds last changed and when it last ran), the
    points its periods are on and when its sync last saw them, each such rule's last word "not judged" on those
    points (rule_judgement), and, for a unit whose run status reads off now, whether it has been off since its
    fault ended (one read of that status point since then, per unit). `tls`: fault_dates.timelines' answers."""
    from baler.single import findings as fx

    fs = [f for f in fs if f.get("id") and f.get("rule_id") and (
        (f.get("kind") == "rule" and not f.get("occurring")) or  # a data item: whether its rule is on (#474 H3)
        (f.get("kind") == "data" and f["rule_id"] != fx.NOT_REPORTING))]
    out: dict = {"rules": {}, "seen": {}, "unjudged": {}, "off": {}}
    if not fs:
        return out
    fids = [f["id"] for f in fs]
    rids = sorted({f["rule_id"] for f in fs})
    with app.pool.connection() as conn:
        rows = {}
        for i in range(0, len(rids), 400):
            part = rids[i:i + 400]
            for r in conn.execute(
                    "SELECT id, enabled, calc_id, max(coalesce(code_edited_at, 0), coalesce(pack_upgraded_at, 0), "
                    f"coalesce(verdict_at, 0)), last_run_at FROM rules WHERE id IN ({','.join('?' * len(part))})", part):
                rows[r[0]] = r
        calc_of = {rid: (rows[rid][2] if rid in rows else int(rid[5:]) if rid.startswith("calc:") and
                         rid[5:].isdigit() else None) for rid in rids}
        cids = sorted({c for c in calc_of.values() if c is not None})
        calcs, audit = {}, {}
        if cids:
            q = ",".join("?" * len(cids))
            calcs = {c: (en, ran) for c, en, ran in conn.execute(
                f"SELECT id, enabled, last_run_at FROM calcs WHERE id IN ({q})", cids)}
            for c, act, ts in conn.execute(
                    f"SELECT calc_id, action, max(ts) FROM calc_audit WHERE calc_id IN ({q}) AND action IN "
                    f"({','.join('?' * len(CALC_CHANGES))}) GROUP BY calc_id, action", (*cids, *CALC_CHANGES)):
                if ts is not None and ts > audit.get(c, (None, 0))[1]:
                    audit[c] = (act, ts)
        for rid in rids:
            cid, r = calc_of[rid], rows.get(rid)
            if cid is not None:  # a periods calc (a rule moved to one is the calc): its on/off, its audit
                got = calcs.get(cid)
                act, ts = audit.get(cid, (None, None))
                ch = max(x for x in (ts, r[3] if r else None, 0) if x is not None) or None
                out["rules"][rid] = {"exists": got is not None, "on": bool(got and got[0]), "changed": ch,
                                     "how": "rolled back" if act == "rollback" else "changed",
                                     "ran": got[1] if got else None}
            elif r is not None:
                out["rules"][rid] = {"exists": True, "on": bool(r[1]), "changed": r[3] or None, "how": "changed",
                                     "ran": r[4]}
            elif rid in NOT_OUR_RULES or rid.startswith(NOT_OUR_PREFIXES):
                continue  # a controller's, a connection's or a mirrored alarm: no Baler rule to change (state 3/1)
            else:
                out["rules"][rid] = {"exists": False, "on": False, "changed": None, "how": "deleted", "ran": None}
        for i in range(0, len(fids), 500):
            part = fids[i:i + 500]
            for fid, uri, seen in conn.execute(
                    "SELECT finding_id, point_uri, max(seen_at) FROM finding_occurrences WHERE finding_id IN "
                    f"({','.join('?' * len(part))}) GROUP BY finding_id, point_uri", part):
                pts, last = out["seen"].get(fid, (set(), 0))
                pts.add(uri)
                out["seen"][fid] = (pts, max(last, seen or 0))
        for i in range(0, len(rids), 400):
            part = rids[i:i + 400]
            for rid, uri, why in conn.execute(
                    "SELECT rule_id, point_uri, reason FROM rule_judgement WHERE judged = 0 AND rule_id IN "
                    f"({','.join('?' * len(part))})", part):
                out["unjudged"][(rid, uri)] = why or "an input unknown"
        # a unit off now: its run status point's latest reading off, and current (not_reporting_minutes)
        status = run_status(app)
        cand = {}
        for f in fs:
            p = status.get(f.get("subject") or "")
            if p:
                cand.setdefault(p, []).append(f)
        if cand:
            limit = now - fx.settings(app)["not_reporting_minutes"] * 60
            ps = sorted(cand)
            last = {}
            for i in range(0, len(ps), 500):
                part = ps[i:i + 500]
                for uri, ts, kind, v, s in conn.execute(
                        "SELECT uri, last_ts, last_kind, last_v, last_s FROM points WHERE uri IN "
                        f"({','.join('?' * len(part))})", part):
                    last[uri] = (ts / 1000 if ts is not None else None, _off_word(s if s is not None else v))
            for p, mine in cand.items():
                ts, word = last.get(p, (None, None))
                if ts is None or ts < limit or word != 0.0:
                    continue  # not known to be off now: never guessed
                # one a rule change or its rule's "not judged" decides first is never read for (not_now precedence)
                mine = [f for f in mine if not _changed(f, out, _end(f, (tls or {}).get(f["id"])))
                        and not _unjudged(f, out)]
                ends = [e for e in (_end(f, (tls or {}).get(f["id"])) for f in mine) if e is not None]
                if not ends:
                    continue
                on = _last_on(conn, p, min(ends) + UNIT_OFF_SLACK_S, now)
                for f in mine:
                    out["off"][f["id"]] = {"point": p, "last_on": on}
    return out


def _end(f: dict, tl: dict | None) -> float | None:
    """When the fault last ended: its timeline's end, else the finding's last seen."""
    return (tl or {}).get("end") or f.get("last_seen")


def _changed(f: dict, facts: dict, end: float | None) -> dict | None:
    """Its rule, when it is deleted, switched off, or changed after the fault was last seen (its end, or when the
    findings sync last saw one of its periods, whichever is later): not_now's state 4. None otherwise."""
    rule = facts.get("rules", {}).get(f["rule_id"])
    if rule is None:
        return None
    _pts, seen = facts.get("seen", {}).get(f["id"], (set(), 0))
    if not rule["exists"] or not rule["on"] or (rule["changed"] and rule["changed"] > max(end or 0, seen or 0)):
        return rule
    return None


def _unjudged(f: dict, facts: dict) -> str | None:
    """Its rule's last word "not judged" on one of the points its periods are on (rule_judgement), if any."""
    pts, _seen = facts.get("seen", {}).get(f["id"], (set(), 0))
    return next((facts["unjudged"][(f["rule_id"], u)] for u in sorted(pts) if (f["rule_id"], u) in
                 facts.get("unjudged", {})), None)


def _cannot(words: str) -> str:
    """judgeable()'s not-judged words as "Cannot be checked now: <reason>" (the same reason text)."""
    import re

    w = (words or "not judged").strip()
    m = re.match(r"not judged since (.+?) \((.+)\)$", w)
    if m:
        return f"Cannot be checked now: {m.group(2)} since {m.group(1)}"
    m = re.match(r"not judged since ([^:]+): (.+)$", w)
    if m:
        return f"Cannot be checked now: {m.group(2)} (since {m.group(1)})"
    m = re.match(r"not judged (from .+? to .+?): (.+)$", w)
    if m:
        return f"Cannot be checked now: {m.group(2)} ({m.group(1)})"
    rest = w[len("not judged"):].lstrip(": ") if w.startswith("not judged") else w
    return f"Cannot be checked now: {rest or 'not judged'}"


def not_now(f: dict, j: dict | None, tl: dict | None, facts: dict, tz: str) -> dict | None:
    """THE one answer to "what does it mean that this fault is not on now" (#472), for a rule finding whose fault
    is not occurring; None for any other (a fault on now, one raised by hand), except a data item (a sensor
    health rule's) whose rule is switched off or deleted: state 4 whether or not its alarms are still open (#474
    review H3: with its rule off nobody checks its points, so it is never "Not reporting" or "Stuck" from them).
    One of four states, each with its own words:

    1. stopped: "Stopped <time>", the time the fault ended (fault_dates' end, in the site's clock);
    2. unit_off: its unit's run status reads off now, and has not read on since the fault ended, so the fault was
       on the last time it ran: "Unit is off; fault was on the last time it ran (<time>)". Only when the unit's
       fan or run status point says so (run_status: its own, or its AHU's fan through airRef/ahuRef); a rule's
       guard is never read for it. With no such point, never guessed (1 or 3 instead);
    3. cannot_check: the check cannot be judged now: judgeable() says not judged (its points stopped, its rule
       could not check its unit, its clear check is late), or its rule's last word on its points is "not judged"
       (rule_judgement: "data too coarse", "no run status"), as Alarms says it: "Cannot be checked now: <reason>";
    4. rule_changed: its rule was edited, rolled back, switched off or deleted after the fault was last seen (its
       fault's end, or when the findings sync last saw it, whichever is later): "Rule changed <time>; not
       re-checked since" (or "checked since, fault not seen"), "Rule rolled back <time>; ...", "Rule switched
       off; not checked since <time>", "Rule deleted; no longer checked".

    PRECEDENCE when more than one holds: 4, then 3, then 2, then 1 (a changed rule says nothing about the fault as
    it was; a check that cannot run now says nothing about the unit; a unit off says why the fault is not seen).
    `j`: judgeable()'s answer as public() puts it; `tl`: the finding's timeline; `facts`: not_now_facts() for a
    list holding it."""
    from baler.single import findings as fx

    if f.get("kind") == "data" and f.get("id") and f.get("rule_id") and f["rule_id"] != fx.NOT_REPORTING:
        # a data item (#474 review H3): only state 4, and only its rule switched off or deleted, open alarms or
        # not: nobody checks its points, so neither "Not reporting" nor "Stuck" may be said of them
        rule = facts.get("rules", {}).get(f["rule_id"])
        if rule is None or (rule["exists"] and rule["on"]):
            return None
        end = _end(f, tl) if not f.get("occurring") else None
        out = {"end": end, "end_local": fx.local(end, tz)}
        return _rule_changed(out, rule, tz)
    if not f.get("id") or f.get("kind") != "rule" or not f.get("rule_id") or f.get("occurring"):
        return None
    if j and j.get("on"):
        return None
    end = _end(f, tl)
    out = {"end": end, "end_local": fx.local(end, tz)}
    rule = _changed(f, facts, end)
    if rule is not None:  # 4: the rule changed
        return _rule_changed(out, rule, tz)
    if j is not None and not j.get("ok"):  # 3: cannot be checked now, in judgeable()'s reason text
        return {**out, "state": CANNOT_CHECK, "words": _cannot(j.get("words") or "not judged"),
                "reason": j.get("reason")}
    why = _unjudged(f, facts)  # 3: its rule's last word on its points, as Alarms says it
    if why:
        return {**out, "state": CANNOT_CHECK, "words": f"Cannot be checked now: {why}", "reason": why}
    off = facts.get("off", {}).get(f["id"])
    if off and end is not None and (off["last_on"] is None or off["last_on"] <= end + UNIT_OFF_SLACK_S):
        return {**out, "state": UNIT_OFF, "point": off["point"],
                "words": f"Unit is off; fault was on the last time it ran ({fx.local(end, tz)})"}
    return {**out, "state": STOPPED, "words": f"Stopped {out['end_local']}" if end is not None else "Stopped"}


def _rule_changed(out: dict, rule: dict, tz: str) -> dict:
    """not_now's state 4 in its words: deleted, switched off, rolled back or changed."""
    from baler.single import findings as fx

    if not rule["exists"]:
        return {**out, "state": RULE_CHANGED, "how": "deleted", "at": None, "words": "Rule deleted; no longer checked"}
    if not rule["on"]:
        ran = fx.local(rule["ran"], tz) if rule["ran"] else None
        return {**out, "state": RULE_CHANGED, "how": "switched off", "at": rule["ran"],
                "words": f"Rule switched off; not checked since {ran}" if ran else
                "Rule switched off; not checked since"}
    again = rule["ran"] is not None and rule["ran"] > rule["changed"]
    return {**out, "state": RULE_CHANGED, "how": rule["how"], "at": rule["changed"],
            "words": f"Rule {rule['how']} {fx.local(rule['changed'], tz)}; " + (
                "checked since, fault not seen" if again else "not re-checked since")}


# ------------------------------------------------------------------ the chart's window

def chart_window(start: float, end: float | None, now: float) -> tuple[float, float]:
    """The window a chart of a fault period covers: the period with a quarter of its length either side, at least
    MARGIN_MIN_S, never past now, and at most WINDOW_MAX_S long; a longer one keeps its end (the most recent part)
    and its start is said beside it. A fault still on runs to now. A period stored as beginning or ending after now
    (a clock ahead) is drawn up to now; its own times are said beside the chart (the evidence's "period")."""
    s = min(start, now)
    e = max(s, now if end is None else min(end, now))
    m = max(MARGIN_MIN_S, MARGIN_SHARE * (e - s))
    a, b = s - m, min(e + m, now)
    if b - a > WINDOW_MAX_S:
        a = b - WINDOW_MAX_S
    return a, b


COVER_SLACK_S = 900.0  # a frozen window ending this close to now shows a fault still on up to now


def covers(window: dict | None, period: dict | None, now: float) -> bool:
    """Whether a chart window shows a period as it is: its END (now, for one still on) inside the window, and its
    start too (or the window as long as a chart is: a longer period shows its end). A frozen window over only the
    first hours of a fault still on does not show it: a chart drawn now goes beside it."""
    if not window or not period:
        return False
    a, b = window.get("start"), window.get("end")
    if a is None or b is None:
        return False
    s, e = period["start"], period.get("end")
    end = min(e, now) if e is not None else now
    if not (a <= end <= b + (COVER_SLACK_S if e is None else 1)):
        return False
    return a <= s or b - a >= WINDOW_MAX_S - 60
