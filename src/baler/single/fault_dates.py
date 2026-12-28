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

from baler.single import connector_alarms as _ca
from baler.single import fault_validity as _fv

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
        groups: dict = {}
        for aid, (fid, root) in held.items():
            if (fid, root) not in groups:
                occ = _occ_rows(conn, fid, root)
                groups[(fid, root)] = _group_start(conn, occ, None) if occ else None
            if groups[(fid, root)]:
                out[aid] = groups[(fid, root)]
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


def timelines(app, fs: list[dict], now: float, full: bool = False) -> dict[int, dict]:
    """{finding id: its answer} for many findings in a fixed number of queries (a list, Today): finding(), but the
    earlier periods (the finding's own page says them) only with `full`."""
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


def finding(app, f: dict, now: float, full: bool = True) -> dict:
    """A finding's start, end, periods, count and hours, and the periods of the same fault before it: what every
    page says of it. start_known False: only when it was found is known ("found"). Its hours, and the earlier
    periods' count and hours, are fault history's for the same rule, equipment and range."""
    from baler.single import findings as fx

    if _plain(f):
        return _plain_answer(app, f, fx.site_tz(app, f.get("site") or None))
    return timelines(app, [f], now, full)[f["id"]]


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
