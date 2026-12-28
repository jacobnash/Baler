"""Whether a fault's inputs were valid when it was judged (OP-1, the asymmetry rule): a STORED property of each
fault period (alarms.inputs_valid 1 or 0, alarms.inputs_why), written once from the readings around the time the
fault began, never from the unit's state now.

- valid: its point had a reading no older than not_reporting_minutes when the fault began; a controller's own
  alarm (the controller judged it) and a data-health rule's period (it judges the data itself) are valid too.
- not valid: its point had stopped reporting before the fault began ("judged on stale data").
- undecided (stored as not valid, the reason starting "undecided"): no reading of its point at or before the
  time it began is stored, so it can't be told; never held as a building fault.
- split: a period stored not valid (a frame rule carries a stale point's last value forward) that is still matching
  at an evaluation where its inputs are valid is closed there (cleared_why "split", which is no clear) and a new
  period, valid, goes on from that time (`continues` the stale one): a building fault from its first valid
  evaluation, never earlier. Its fault BEGAN where the stale part did, so the split is never "cleared and came
  back" (findings' recurrence and "persists"), and never notified as a clear or a new fault. Live (alarms.apply)
  and in a backfill (at the replay's first step from the point's next reading); once a period at most. A periods
  calc's own periods are not split here (calc_periods judges and merges its spans itself).

Every stage that asks "is this a real building fault?" reads the stored flag (findings.sync, its retry list,
raise_finding, fault history); what can be judged NOW is judgeable()'s, an overlay that never changes it."""

from __future__ import annotations

import logging
import time

log = logging.getLogger(__name__)

UNDECIDED = "undecided"
BATCH = 2000  # older periods stamped per sync (the migration of a database that had alarms before this)


def _limit_s(app) -> float:
    from baler.single import findings as fx

    return fx.settings(app)["not_reporting_minutes"] * 60


def judge(conn, rule: dict | None, rule_id: str, point: str, opened: float, limit_s: float) -> tuple[int, str]:
    """(1 or 0, why) for one fault period, from the readings around when it began."""
    from baler import bacnet_alarms as ba
    from baler.single import calc_quality
    from baler.single import history as hist

    if rule_id == ba.RULE_ID:
        return 1, "the controller's own alarm"
    if (rule or {}).get("pack_rule") in calc_quality.HEALTH:
        return 1, "a data-health rule: it judges the data itself"
    got = hist.value_before(conn, point, int(opened * 1000) + 1)
    if got is None:
        return 0, f"{UNDECIDED}: no reading of its point is stored from before it began"
    age = opened - got[0] / 1000
    if age <= limit_s:
        return 1, "its point was reporting when it began"
    return 0, f"judged on stale data: its point had not reported for {round(age / 60)} min when it began"


def system_targets(app, conn, uris) -> set[str]:
    """The ones of `uris` that are about the system itself (#416): neither a point nor equipment (nor a site), told by
    what each is: a points row (a point, its history kept or deleted), or a record in the graph tagged point, equip
    or site, is the building's; anything else (a connector, a gateway, a device, a process, the server: no record,
    or a record that is none of those) is the system's. Never by whether it has stored history. An alarm on one has
    no readings to be valid or stale on: its inputs_valid flag says nothing about it, and it always notifies
    (notify.owed)."""
    import openhay as oh

    from baler import haystack_api as ha

    uris = list(dict.fromkeys(uris))
    building: set[str] = set()
    for i in range(0, len(uris), 500):
        part = uris[i:i + 500]
        building |= {u for (u,) in conn.execute(f"SELECT uri FROM points WHERE uri IN ({','.join('?' * len(part))})",
                                                part)}
    rest = [u for u in uris if u not in building]
    if rest:
        try:
            recs = app.backend.read_ids([oh.Ref(ha.uri_to_ref(u)) for u in rest])
        except Exception:  # noqa: BLE001 - can't tell what it is: the building's (the validity check stands)
            return set()
        for u, rec in zip(rest, recs):
            if rec and any(k in rec for k in ("point", "equip", "site")):
                building.add(u)
    return {u for u in uris if u not in building}


def stamp(app, conn, where: str, args: tuple = (), limit: int | None = None) -> int:
    """Write the flag on the alarm rows matching `where` that have none yet. Returns how many."""
    from baler.single import findings as fx

    rules = fx.all_rules(app)
    lim = _limit_s(app)
    rows = conn.execute(f"SELECT id, rule_id, point_uri, opened_at FROM alarms WHERE inputs_valid IS NULL AND "
                        f"({where}) ORDER BY id DESC LIMIT ?", (*args, int(limit) if limit else -1)).fetchall()
    for aid, rid, uri, opened in rows:
        ok, why = judge(conn, rules.get(rid), rid, uri, opened, lim)
        conn.execute("UPDATE alarms SET inputs_valid = ?, inputs_why = ? WHERE id = ? AND inputs_valid IS NULL",
                     (ok, why, aid))
    return len(rows)


CONTINUES_WHY = "goes on from the period it continues"  # its start's answer (fault_dates.CONTINUES, #475)
SPLIT = "split"  # cleared_why of a stale-judged period closed where its inputs became valid: not a clear
SPLIT_WHY = (f"{SPLIT}: its inputs were valid from here, so the fault goes on as a new period judged on valid "
             "inputs (not a clear)")


def _continue(conn, aid: int, at: float, cleared: float | None, valid: tuple[int, str]) -> int:
    """Close stale-judged period `aid` at `at` (a split, never a clear) and open the period that continues it from
    `at`, stamped valid. Returns the new period's id.

    An ack does NOT go with it: an ack on the stale-judged part acknowledged a non-fault (the asymmetry rule), so
    the valid part is a new open, unacknowledged, and escalates like any other. A mute in force DOES go with it: a
    mute is a person's explicit silencing of the source, whatever the data said when they set it."""
    conn.execute("UPDATE alarms SET cleared_at = ?, cleared_why = ? WHERE id = ? AND cleared_why IS NULL",
                 (at, SPLIT_WHY, aid))
    new = conn.execute(
        "INSERT INTO alarms (rule_id, point_uri, message, severity, opened_at, cleared_at, "
        "backfilled, calc_id, version, inputs_valid, inputs_why, continues, start_known, opened_why) SELECT rule_id, "
        "point_uri, message, severity, ?, ?, backfilled, calc_id, version, ?, ?, id, 1, ? FROM alarms WHERE id = ? "
        "RETURNING id", (at, cleared, valid[0], valid[1], CONTINUES_WHY, aid)).fetchone()[0]
    conn.execute("UPDATE alarm_mutes SET alarm_id = ? WHERE alarm_id = ? AND ended_at IS NULL", (new, aid))
    return new


def split_live(app, conn, rule: dict, still: dict[str, int], now: float) -> list[int]:
    """The live rules pass (alarms.apply), for the open periods `still` matching now ({point uri: id}): one stored
    judged on stale data (or undecided) whose inputs are valid at this evaluation is split here: closed now, and
    a new period from now judged on valid inputs, a building fault from its first valid evaluation, never
    earlier. At most once a period: the new one is valid, and one valid from the start is never split."""
    from baler.single import findings as fx

    if not still:
        return []
    ids = list(still.values())
    stale = [(a, u) for a, u in conn.execute(
        f"SELECT id, point_uri FROM alarms WHERE id IN ({','.join('?' * len(ids))}) AND inputs_valid = 0 AND "
        "cleared_at IS NULL AND continues IS NULL", ids)]
    if not stale:
        return []
    lim, rid = _limit_s(app), rule["id"]
    r = fx.all_rules(app).get(rid) or rule
    out = []
    for aid, uri in stale:
        ok, why = judge(conn, r, rid, uri, now, lim)
        if ok == 1:
            out.append(_continue(conn, aid, now, None, (ok, why)))
    return out


def split_replayed(app, conn, rule: dict, ids: list[int], step_s: float) -> int:
    """A backfill's periods (alarms.backfill): one judged on stale data whose fault went on after its point
    reported again is split at the first step of the replay from that reading, as split_live does live."""
    from baler.single import findings as fx
    from baler.single import history as hist

    if not ids:
        return 0
    lim, rid, n = _limit_s(app), rule["id"], 0
    r = fx.all_rules(app).get(rid) or rule
    for i in range(0, len(ids), 500):
        part = ids[i:i + 500]
        for aid, uri, a, b in conn.execute(
                f"SELECT id, point_uri, opened_at, cleared_at FROM alarms WHERE id IN ({','.join('?' * len(part))}) "
                "AND inputs_valid = 0 AND continues IS NULL AND cleared_why IS NULL", part).fetchall():
            back = hist.next_after(conn, uri, int(a * 1000))
            if back is None:
                continue
            at = -(-(back / 1000) // step_s) * step_s  # the replay's first step at or after the reading
            if b is not None and at >= b:
                continue  # it cleared before its point reported again: judged on stale data throughout
            ok, why = judge(conn, r, rid, uri, at, lim)
            if ok == 1:
                _continue(conn, aid, at, b, (ok, why))
                n += 1
    return n


def stamp_ids(app, ids: list[int]) -> int:
    """At the moment a fault period is stored (judged): its flag, written once."""
    if not ids:
        return 0
    with app.pool.connection() as conn:
        n = 0
        for i in range(0, len(ids), 500):
            part = ids[i:i + 500]
            n += stamp(app, conn, f"id IN ({','.join('?' * len(part))})", tuple(part))
        return n


def stamp_pending(app, since: float, now: float | None = None) -> dict:
    """Every recent period without a flag (open, or cleared since `since`), then a batch of older ones: the
    migration, newest first. Any writer that stored a period without one is covered here too."""
    now = now or time.time()
    with app.pool.connection() as conn, conn.transaction():
        recent = stamp(app, conn, "cleared_at IS NULL OR cleared_at > ?", (since,))
        older = stamp(app, conn, "1", (), limit=BATCH)
    return {"recent": recent, "older": older}


def counts(app) -> dict:
    """{valid, stale, undecided, unstamped} over every fault period stored."""
    with app.pool.connection() as conn:
        v, st, u, n = conn.execute(
            "SELECT coalesce(sum(inputs_valid = 1), 0), coalesce(sum(inputs_valid = 0 AND inputs_why NOT LIKE "
            "'undecided%'), 0), coalesce(sum(inputs_valid = 0 AND inputs_why LIKE 'undecided%'), 0), "
            "coalesce(sum(inputs_valid IS NULL), 0) FROM alarms").fetchone()
    return {"valid": v, "stale": st, "undecided": u, "unstamped": n}


def mark_rows(app, rows: list[dict], start: float, end: float) -> None:
    """Fault history: each row says how many of its periods in the range were judged on stale or undecided
    inputs (from the stored flag), and is marked not a building fault when none was judged on valid inputs."""
    from baler import haystack_api as ha

    if not rows:
        return
    with app.pool.connection() as conn:
        got: dict[tuple, list] = {}
        for rid, uri, ok, why in conn.execute(
                "SELECT rule_id, point_uri, inputs_valid, inputs_why FROM alarms WHERE opened_at < ? AND "
                "(cleared_at IS NULL OR cleared_at > ?)", (end, start)):
            got.setdefault((rid, uri), []).append((ok, why))
    for r in rows:
        flags = [x for p in r.get("point_ids") or [] for x in got.get((r.get("rule_id"), ha.ref_to_uri(p)), [])]
        bad = [w for ok, w in flags if ok != 1]
        if bad:
            r["inputs"] = {"not_valid": len(bad), "of": len(flags), "why": bad[0] or "not checked yet",
                           "building_fault": len(bad) < len(flags)}
