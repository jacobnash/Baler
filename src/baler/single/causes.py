"""
#397: one cause said once. When a data feed stops at a site, Today and Alarms say it as one line, with how many items
wait on it, and every one of those items listed under it; not as many separate problems.

A feed is one connection at one site (findings.connector_of: a Haystack source, the BACnet driver, a field
connection, a calculation's outputs), the same unit the "Not reporting: <connection>" data item is made for. It is
DOWN only when the server knows it: every one of its points at that site is not reporting now (findings.reporting,
the one reading of "not reporting"), at least one of them reported once, and its data item is open and occurring.
Some of its points still reporting is not a feed down (each silent sensor may be its own problem): nothing is
grouped then, and every item is said as before.

What waits on a down feed, and nothing else:
- a finding its rule cannot judge only because its data stopped (judgeable()'s reason is the data-gap one, not its
  rule's run or a point gone from the model), every one of its stopped points on that feed, every point it has still
  in the model; a finding also waiting on another feed, or with no points recorded, is not grouped;
- a unit not reporting whose every point is on that feed;
- an open alarm on one of the feed's points (Alarms).
Nothing is hidden: the line states how many it holds and lists each; the counts elsewhere (the header, the totals,
by rule, the exports, the Alarms counts) are untouched. Only what the reader's own lists hold is grouped, and a feed
is one site's, so a reader limited to some sites learns nothing of another through it.

Cost: no query per row. down() works over the point map and the readings reporting() already read; Today adds one
query (chunked) for the points of the findings that could wait on a feed; Alarms adds reporting(), one query for the
data items, and one read of the units' records.
"""

from __future__ import annotations

from baler.single import findings as fx


def down(rep: dict) -> dict[str, dict]:
    """{data item subject: the feed} for every feed down now, from reporting()'s answer: its site, connection key,
    points (all of them at that site), how many, and its last reading (the newest of its points)."""
    by: dict[tuple, list[str]] = {}
    for u, (_e, s) in rep["map"].items():
        if s:
            by.setdefault((s, fx.connector_of(u)), []).append(u)
    out = {}
    for (site, key), pts in by.items():
        if not all(u in rep["stale"] for u in pts):
            continue
        lasts = [rep["last"][u] for u in pts if rep["last"].get(u)]
        if lasts:  # never reported at all: no data item is made for it (findings._not_reporting)
            out[f"conn:{site}:{key}"] = {"site": site, "key": key, "points": frozenset(pts), "of": len(pts),
                                         "last": max(lasts)}
    return out


def words(feed: dict, tz: str) -> str:
    """What a feed down says of itself: "none of its 12 points has reported since 2026-12-23 12:00 EST"."""
    at = fx.local(feed["last"], tz)
    if feed["of"] == 1:
        return f"its one point has not reported since {at}"
    return f"none of its {feed['of']} points has reported since {at}"


def _line(item: dict, feed: dict, tz: str) -> dict:
    return {"key": item["subject"], "finding": {"id": item["id"], "ref": item["ref"]}, "title": item["title"],
            "words": words(feed, tz), "since_local": fx.local(feed["last"], tz), "points": feed["of"]}


def _points_of(app, fids: list[int]) -> dict[int, set[str]]:
    out: dict[int, set[str]] = {}
    with app.pool.connection() as conn:
        for i in range(0, len(fids), 500):
            part = fids[i:i + 500]
            for fid, u in conn.execute(f"SELECT DISTINCT finding_id, point_uri FROM finding_occurrences WHERE "
                                       f"finding_id IN ({','.join('?' * len(part))})", part):
                out.setdefault(fid, set()).add(u)
    return out


def waiting(f: dict) -> bool:
    """A finding that cannot be judged now only because its data stopped (judgeable(), through public())."""
    j = f.get("judgeable") or {}
    return (f.get("kind") == "rule" and not j.get("ok") and not j.get("on")
            and (j.get("reason") or "").endswith(fx.GAP_REASON))


def today(app, site: str, every: list[dict], pool: list[dict], units: list[dict], rep: dict, tz: str) -> list[dict]:
    """Today's lines, one a feed down at this site whose data item the reader's list (`every`) holds and that
    something waits on: the line, the ids of the findings of `pool` waiting on it, and the units not reporting on it."""
    feeds = {k: v for k, v in down(rep).items() if v["site"] == site}
    items = {f["subject"]: f for f in every if f["kind"] == "data" and f["rule_id"] == fx.NOT_REPORTING
             and f["occurring"] and f["state"] not in fx.CLOSED and f["subject"] in feeds}
    if not items:
        return []
    found: dict[str, list] = {k: [] for k in items}
    cands = [f for f in pool if waiting(f)]
    pts = _points_of(app, [f["id"] for f in cands]) if cands else {}
    for f in cands:
        ps = pts.get(f["id"])
        if not ps or any(u not in rep["map"] for u in ps):  # no points recorded, or one gone: not known
            continue
        stale = [u for u in ps if u in rep["stale"]]
        hit = [k for k in items if stale and all(u in feeds[k]["points"] for u in stale)]
        if len(hit) == 1:
            found[hit[0]].append(f["id"])
    mine: dict[str, list[str]] = {}
    for u, (e, s) in rep["map"].items():
        if e and s == site:
            mine.setdefault(e, []).append(u)
    quiet: dict[str, list] = {k: [] for k in items}
    for u in units:
        ps = mine.get(u["equip"])
        if u["state"] != "not_reporting" or not ps:
            continue
        hit = [k for k in items if all(p in feeds[k]["points"] for p in ps)]
        if len(hit) == 1:
            quiet[hit[0]].append(u["equip"])
    return [{**_line(items[k], feeds[k], tz), "finding_ids": found[k], "unit_ids": quiet[k]}
            for k in sorted(items, key=lambda k: items[k]["title"]) if found[k] or quiet[k]]


def alarms(app, open_alarms: list[tuple], now: float) -> dict[int, dict]:
    """{alarm id: the feed down it is on} for open alarms (id, point uri) on a point of a feed down now, with the
    unit the point is on, by name. Only feeds whose data item is open and occurring."""
    if not open_alarms:
        return {}
    rep = fx.reporting(app, now)
    feeds = down(rep)
    if not feeds:
        return {}
    with app.pool.connection() as conn:
        rows = conn.execute("SELECT id, number, site, subject, title FROM findings WHERE rule_id = ? AND "
                            "occurring = 1 AND state NOT IN (?, ?)", (fx.NOT_REPORTING, *fx.CLOSED)).fetchall()
    items = {s: {"id": i, "ref": f"F-{n}", "site": site, "subject": s, "title": t} for i, n, site, s, t in rows
             if s in feeds and feeds[s]["site"] == site}
    if not items:
        return {}
    of = {u: k for k in items for u in feeds[k]["points"]}
    hits = [(aid, u, of[u]) for aid, u in open_alarms if u in of]
    equips = sorted({rep["map"][u][0] for _a, u, _k in hits if rep["map"][u][0]})
    names = {e: fx._dis(r, e) for e, r in fx._records(app, equips).items()}
    tzs = {k: fx.site_tz(app, items[k]["site"]) for k in {k for _a, _u, k in hits}}
    lines = {k: _line(items[k], feeds[k], tzs[k]) for k in tzs}
    out = {}
    for aid, u, k in hits:
        e = rep["map"][u][0]
        out[aid] = {**lines[k], "unit": names.get(e, e) if e else None}
    return out
