"""Data quality for calculations (design E): coverage, members, masking faulted inputs.

- **Coverage** of an output sample: the share of its bucket each input actually covered, judged by that input's
  own usual interval (the median gap between its readings, as `silent()` judges). A reading covers from its time
  to the next reading or one usual interval on, whichever is sooner. The sample's coverage is its worst input's.
  Only bucketed outputs (an `interval`, or a KPI's day) have one; a pointwise series has none.
- **Members**: an input that is every matching point (`{all: filter}`, a site's zones) counts the members that
  covered at least `min_coverage` of the bucket: "20 of 21 zones".
- A sample is **partial** when its coverage is under `min_coverage` (default 0.9) or its members' share under
  `min_members` (default 0.9). It is stored all the same; roll-ups follow the calc's `partial` rule.
- Kept sparse in `calc_quality`: a row only for a sample that wasn't whole (coverage under 1 or a member
  short). No row: whole. Keyed by the output's history uri, so a version computed beside the live one keeps its
  own (under its staging uri) and accepting or rolling back swaps them with the values.
- **Masking**: with `mask_faulted` (the default), an input point inside a sensor-health period (a pack's "Sensor
  not reporting", "Sensor flatlined" or an impossible reading) is absent for that span, not its reading, and
  coverage counts it missing. A sensor-health period that opens, moves or goes logs its span as a masking change
  (dirty_log.mask = 1), so the calcs that mask recompute it; periods calcs (rules) don't mask, and ignore it.
"""

from __future__ import annotations

HEALTH = ("sensor_stale", "sensor_flat", "sensor_temp_range", "sensor_humidity_range")
FULL = 0.999  # coverage at or above this is whole (no row)


def settings(d: dict) -> dict:
    q = d.get("quality") or {}
    return {"min_coverage": float(q.get("min_coverage", 0.9)), "min_members": float(q.get("min_members", 0.9)),
            "partial": q.get("partial", "exclude"), "mask_faulted": bool(q.get("mask_faulted", True))}


def health_ids(conn) -> tuple[list[int], list[str]]:
    """(periods calc ids, rule ids) whose periods are sensor-health faults: from the packs' sensor rules."""
    from baler.single import calcs

    cids = [cid for cid, d in calcs._all(conn).items() if d.get("shape") == "periods" and d.get("pack_rule") in HEALTH]
    q = ",".join("?" * len(HEALTH))
    rids = [r[0] for r in conn.execute(f"SELECT id FROM rules WHERE pack_rule IN ({q})", HEALTH).fetchall()]
    return cids, rids


def faults(conn, uris: list[str], a_ms: int, b_ms: int, now_ms: int) -> dict[str, list[dict]]:
    """{point uri: [{"start", "end" (ms), "fault", "id"}]}: the sensor-health periods on these points that
    overlap [a_ms, b_ms), in order. An open one runs to `now_ms`."""
    if not uris:
        return {}
    cids, rids = health_ids(conn)
    if not cids and not rids:
        return {}
    who = []
    args: list = []
    if cids:
        who.append(f"calc_id IN ({','.join('?' * len(cids))})")
        args += cids
    if rids:
        who.append(f"(calc_id IS NULL AND rule_id IN ({','.join('?' * len(rids))}))")
        args += rids
    out: dict[str, list[dict]] = {}
    for i in range(0, len(uris), 400):
        part = uris[i:i + 400]
        for aid, uri, s, e, msg in conn.execute(
                f"SELECT id, point_uri, opened_at, cleared_at, message FROM alarms WHERE ({' OR '.join(who)}) "
                f"AND point_uri IN ({','.join('?' * len(part))}) AND opened_at * 1000 < ? "
                f"AND coalesce(cleared_at * 1000, ?) > ? ORDER BY opened_at",
                (*args, *part, b_ms, now_ms, a_ms)).fetchall():
            end = int(e * 1000) if e is not None else now_ms
            out.setdefault(uri, []).append({"start": int(s * 1000), "end": end, "fault": msg, "id": aid,
                                            "open": e is None})
    return out


def replace(conn, uri: str, a: int, b: int, q: dict | None) -> None:
    """The quality rows of output `uri` in [a, b) become `q` ({"t", "cov", "ok", "n"}, the imperfect samples)."""
    conn.execute("DELETE FROM calc_quality WHERE uri = ? AND ts >= ? AND ts < ?", (uri, a, b))
    if not q or not q.get("t"):
        return
    conn.executemany("INSERT INTO calc_quality (uri, ts, cov, ok, n) VALUES (?, ?, ?, ?, ?)",
                     [(uri, int(t), c, o, n) for t, c, o, n in zip(q["t"], q["cov"], q["ok"], q["n"])
                      if a <= t < b])


def rows(conn, uri: str, a: int, b: int) -> list[tuple]:
    return [tuple(r) for r in conn.execute("SELECT ts, cov, ok, n FROM calc_quality WHERE uri = ? AND ts >= ? "
                                           "AND ts < ? ORDER BY ts", (uri, a, b)).fetchall()]


def copy(conn, src: str, dst: str, a: int, b: int) -> None:
    """dst's rows in [a, b) become src's (a version's swap, as its values)."""
    got = rows(conn, src, a, b)
    replace(conn, dst, a, b, {"t": [r[0] for r in got], "cov": [r[1] for r in got], "ok": [r[2] for r in got],
                              "n": [r[3] for r in got]})


def drop_prefix(conn, prefix: str) -> None:
    conn.execute("DELETE FROM calc_quality WHERE uri >= ? AND uri < ?", (prefix, prefix + "￿"))


def is_partial(cov, ok, n, s: dict) -> bool:
    if cov is not None and cov < s["min_coverage"]:
        return True
    return bool(n) and ok is not None and ok / n < s["min_members"]


def says(cov, ok, n, s: dict, members_word: str = "members") -> str:
    parts = []
    if n:
        parts.append(f"{ok} of {n} {members_word}")
    if cov is not None and cov < FULL:
        parts.append(f"inputs covered {cov * 100:.0f} %")
    if not parts:
        return "whole"
    return ", ".join(parts) + (": partial" if is_partial(cov, ok, n, s) else "")


def mark_mask(conn, uri: str, a_s: float, b_s: float) -> None:
    """A sensor-health period changed on `uri` over [a_s, b_s] (seconds): the calcs that mask it recompute that."""
    pid = conn.point_ids([uri]).get(uri)
    if pid is not None:
        conn.execute("INSERT INTO dirty_log (p, from_ms, to_ms, mask) VALUES (?, ?, ?, 1)",
                     (pid, int(a_s * 1000), int(b_s * 1000)))
