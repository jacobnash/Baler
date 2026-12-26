"""Copy a running Haystack server (Haxall, SkySpark, another Baler) into a
single-node data directory, then prove the copy.

    python -m baler.single pull-haystack --data DIR --url URL --user U --password-file F \\
        --since 2026-01-01 [--report migration-report.md]

The copy is baler.haystack_puller (the same pull the scale profile runs),
into this directory's graph and history. The proof is checked afterwards and
written to a report (Markdown, plus JSON beside it); the command exits 1 when
anything differs:

- records: every source point, equip and site has a record here, and every
  tag on it matches (refs by what they point at, numbers with their unit,
  dates with their timezone), except tags that describe the source server's
  own state (NOT_CARRIED, listed in the report). Tags Baler adds (brickClass
  and the like) aren't differences.
- history, every point: what the source returned for the window - count,
  first and last timestamp, and a SHA-256 over (timestamp, value) - against
  what this directory now holds; and the source's own `hisSize` against the
  count held, when the window covers its whole history.
- history, a sample of points re-read from the source through a second,
  independent client (openhay), value for value.
"""

from __future__ import annotations

import hashlib
import json
import math
import os
import random
import struct
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

import openhay as oh

from baler import haystack_api as ha
from baler.single import write_guard

# Tags that describe the source server's own state, not the site: recomputed here
# from what's held, or meaningless outside that server.
NOT_CARRIED = {
    "id": "the record's identity; mapped to Baler's (urn:point:haystack/<source>/<id>)",
    "mod": "when the source last changed the record",
    "hisSize": "the source's sample count (checked against the copy instead)",
    "hisStart": "recomputed from the history held", "hisEnd": "recomputed from the history held",
    "brickHasPart": "a Baler source's link list, recomputed here from siteRef/equipRef",
    "brickFeeds": "a Baler source's link list, recomputed here from the graph",
    "hisStatus": "the source's history state", "hisErr": "the source's history state",
    "hisMaxItems": "Haxall's in-memory history cap",
    "curVal": "recomputed from the newest sample", "curStatus": "recomputed", "curErr": "source runtime state",
    "curSource": "source runtime state",
    "writeVal": "source runtime state", "writeLevel": "source runtime state", "writeStatus": "source runtime state",
    "writeErr": "source runtime state",
}
SAMPLE_POINTS = 100


def point_uri(source: str, ref: str) -> str:
    return f"urn:point:haystack/{source}/{ref}"


def equip_uri(source: str, ref: str) -> str:
    from baler.ingest import haystack_ref_to_equip_uri

    return str(haystack_ref_to_equip_uri(f"{source}:{ref}"))


def _vbytes(v) -> bytes:
    if v is None or (isinstance(v, float) and math.isnan(v)):
        return b"N"
    if isinstance(v, bool):
        return b"T" if v else b"F"
    if isinstance(v, (int, float)):
        return struct.pack("<d", float(v))
    return str(v).encode()


class Digest:
    """count, first, last and a SHA-256 over (ms, value), fed in timestamp order."""

    def __init__(self):
        self.n, self.first, self.last, self.h = 0, None, None, hashlib.sha256()

    def add(self, ms: int, v) -> None:
        self.n += 1
        self.first = ms if self.first is None else self.first
        self.last = ms
        self.h.update(struct.pack("<q", ms) + _vbytes(v))

    def row(self) -> dict:
        return {"n": self.n, "first": self.first, "last": self.last, "sha256": self.h.hexdigest()[:16]}


class TapClient:
    """The puller's client, keeping a Digest of every history row it hands over."""

    def __init__(self, client, start_ms: int, end_ms: int):
        self.client, self.start_ms, self.end_ms = client, start_ms, end_ms
        self._ref, self._rows, self._digests = None, {}, {}
        self.began: dict[str, int] = {}  # where each point's pull began: `since`, or its checkpoint on a re-run

    def read(self, *a, **kw):
        return self.client.read(*a, **kw)

    def his_read(self, id, range):
        rows = self.client.his_read(id, range)
        ref = id.lstrip("@")
        if ref != self._ref:  # the puller reads one point's windows in turn: finish the last one
            self._finish()
            self._ref, self._rows = ref, {}
            self.began[ref] = round(datetime.strptime(range.split(",")[0][:20], "%Y-%m-%dT%H:%M:%SZ")
                                    .replace(tzinfo=timezone.utc).timestamp() * 1000)
        for r in rows:
            if r.get("ts") is not None:
                self._rows[round(r["ts"] * 1000)] = r.get("val")
        return rows

    def _finish(self) -> None:
        if self._ref is None:
            return
        d, lo = Digest(), max(self.start_ms, self.began[self._ref])
        for ms in sorted(self._rows):
            if lo <= ms < self.end_ms:
                d.add(ms, self._rows[ms])
        self._digests[self._ref] = d.row()
        self._ref, self._rows = None, {}

    def digests(self) -> dict[str, dict]:
        self._finish()
        return self._digests


def _ms(v) -> int | None:
    return round(v.timestamp() * 1000) if isinstance(v, datetime) else None


def _held(conn, uri: str, start_ms: int, end_ms: int) -> dict:
    from baler.single import history

    ts, vals = history.read_arrays(conn, uri, start_ms, end_ms)
    d = Digest()
    for t, v in zip(ts.tolist(), vals.tolist() if hasattr(vals, "tolist") else vals):
        d.add(int(t), v)
    return d.row()


def _same(src, dst, ref_map: dict[str, str]) -> str | None:
    """None when a source tag value and the copy's agree; else what changed."""
    if isinstance(src, oh.Ref) and "::" in src.id:  # a library spec: global, not another record
        return None if isinstance(dst, oh.Ref) and dst.id == src.id else f"spec {src.id} -> {dst!r}"
    if isinstance(src, oh.Ref):
        want = ref_map.get(src.id)
        got = ha.ref_to_uri(dst.id) if isinstance(dst, oh.Ref) else None
        return None if want is not None and got == want else f"ref {src.id} -> {got or dst!r}"
    if dst is None:
        return "missing"
    if type(src) is not type(dst):
        return f"type {type(src).__name__} -> {type(dst).__name__}"
    a, b = oh.to_hayson(src), oh.to_hayson(dst)
    if a == b:
        return None
    if isinstance(src, oh.Number):
        if src.unit != dst.unit:
            return f"unit {src.unit!r} -> {dst.unit!r}"
        return f"value {src.val!r} -> {dst.val!r}"
    if isinstance(src, datetime):
        return f"dateTime {oh.to_zinc(src)} -> {oh.to_zinc(dst)}"
    return f"{oh.to_zinc(src)} -> {oh.to_zinc(dst)}"


def compare_records(source_recs: list[dict], target: dict[str, dict], source: str) -> dict:
    ref_map = {}
    for r in source_recs:
        rid = r["id"].id
        ref_map[rid] = point_uri(source, rid) if "point" in r else equip_uri(source, rid)
    missing, diffs, by_kind = [], [], {}
    for r in source_recs:
        uri = ref_map[r["id"].id]
        got = target.get(uri)
        if got is None:
            missing.append(r["id"].id)
            continue
        for tag, val in r.items():
            if tag in NOT_CARRIED:
                continue
            why = _same(val, got.get(tag), ref_map)
            if why is not None:
                kind = why.split(" ", 1)[0]
                by_kind.setdefault(f"{tag}: {kind}", []).append(why)
                diffs.append({"id": r["id"].id, "tag": tag, "what": why})
    return {"source": len(source_recs), "missing": missing, "differences": len(diffs),
            "by_kind": {k: {"n": len(v), "example": v[0]} for k, v in sorted(by_kind.items())},
            "sample": diffs[:50]}


# Each run re-reads this much before a point's checkpoint: a source that writes a sample late,
# or backfills after its own connector was down, still arrives (writes are idempotent by time).
OVERLAP_S = int(os.environ.get("BALER_PULL_OVERLAP_S", "3600"))


@write_guard.as_machine("source")  # what its server or device says (write_guard)
def run(app, url: str, user: str, password: str, source: str, since: datetime,
        point_filter: str, equip_filter: str, report: Path,
        sample_points: int = SAMPLE_POINTS, overlap_s: int | None = None, tls_pin: str | None = None,
        recheck_days: int = 7) -> int:
    """Pull and check. The source down (unreachable, refusing) raises before any checkpoint
    moves; down part-way, the points done keep their checkpoints and the rest don't. Either way
    the next run starts where each point's history is complete to, so nothing is skipped."""
    from baler.haystack_client import HaystackClient
    from baler.haystack_import import import_records
    from baler.haystack_pull_state import get_checkpoint, set_checkpoint
    from baler.haystack_puller import _pull_history
    from baler.ingest import topic_to_point_uri
    from baler.single import niagara_pull

    # a Niagara station with nhaystack: its own path
    refused: list = []
    found = niagara_pull.probe(url, user, password, tls_pin, refused)
    if refused and not _trusted(url):  # neither client trusts it: said with the fingerprint an admin may accept
        raise refused[0]
    if found is not None:
        return niagara_pull.run(app, *found, source, since, report, overlap_s, recheck_days=recheck_days)
    if tls_pin:
        raise RuntimeError("an accepted certificate is used for Niagara (nhaystack) stations only, and this server didn't "
                           "answer as one (sign-in or `about` failed, or it isn't Niagara). Other Haystack servers need a "
                           "certificate that verifies the ordinary way.")

    t0 = time.monotonic()
    end = datetime.now(timezone.utc).replace(microsecond=0)
    start_ms, end_ms = round(since.timestamp() * 1000), round(end.timestamp() * 1000)
    tap = TapClient(HaystackClient(url, user, password), start_ms, end_ms)

    # Records come in typed, through the importer (Refs stay Refs, Numbers keep their
    # units, siteRef is kept and namespaced). The shared puller's ingest stringifies refs
    # and drops units, and tag writes are additive, so it must not write these records too:
    # it is used here for history only, with its checkpoints.
    from baler.haystack_client import RetryingClient

    oc = RetryingClient(oh.Client(url))  # F1: a read on a connection the source closed goes again, once
    oc.login(user, password)
    src_points = _complete(oc.read(point_filter), point_filter)
    src_others = [r for r in _complete(oc.read(equip_filter), equip_filter) if "point" not in r]
    # a source's points keep what its server says they are (writable, limits, states), never where this node's
    # commands go: the route is Windrow's own report (edit.ROUTE_TAGS; write_guard: device), never a remote server's
    from baler.single.edit import ROUTE_TAGS

    def no_route(rows):
        return [{k: v for k, v in r.items() if k not in ROUTE_TAGS} if any(t in r for t in ROUTE_TAGS) else r
                for r in rows]
    src_points, src_others = no_route(src_points), no_route(src_others)
    pulled = {"records": import_records(app.store, src_others + src_points, source), "history_points": 0}
    now = end.timestamp()
    with app.pool.connection() as conn:
        for r in src_points:
            if "his" not in r:
                continue
            ref, topic = r["id"].id, f"haystack/{source}/{r['id'].id}"
            key = str(topic_to_point_uri(topic))
            checkpoint = get_checkpoint(conn, key)
            begin = (max(since.timestamp(), checkpoint - (OVERLAP_S if overlap_s is None else overlap_s))
                     if checkpoint is not None else since.timestamp())
            _pull_history(tap, app.store, conn, topic, ref, begin, now)
            set_checkpoint(conn, key, now)
            pulled["history_points"] += 1
    pull_s = time.monotonic() - t0

    # the source again: what is held against it
    by_uri = {ha.ref_to_uri(r["id"].id): dict(r) for r in app.backend.read_filter("point or equip or site", None)}
    records = compare_records(src_points + src_others, by_uri, source)

    tapped = tap.digests()
    his, bad = [], []
    with app.pool.connection() as conn:
        for r in src_points:
            if "his" not in r:
                continue
            ref = r["id"].id
            got = _held(conn, point_uri(source, ref), start_ms, end_ms)
            lo = max(start_ms, tap.began.get(ref, start_ms))  # a re-run pulls only what's new: compare that part
            want = tapped.get(ref) or Digest().row()
            pulled_part = got if lo == start_ms else _held(conn, point_uri(source, ref), lo, end_ms)
            row = {"id": ref, "dis": r.get("dis"), "source": want, "held": got}
            size, his_start, his_end = r.get("hisSize"), _ms(r.get("hisStart")), _ms(r.get("hisEnd"))
            if (isinstance(size, oh.Number) and his_start is not None and his_start >= start_ms
                    and his_end is not None and his_end < end_ms):
                row["source_hisSize"] = int(size.val)
                if int(size.val) != got["n"]:
                    row["problem"] = f"source hisSize {int(size.val)}, held {got['n']}"
            if want != pulled_part:
                row["problem"] = "what the source returned and what is held differ"
            his.append(row)
            if "problem" in row:
                bad.append(row)
        # independent re-read of a sample
        rnd = random.Random(1)
        sample = rnd.sample([r for r in src_points if "his" in r], min(sample_points, len(his)))
        rng = f"{(since - timedelta(days=1)).date()},{(end + timedelta(days=1)).date()}"
        sampled = []
        for r in sample:
            ref = r["id"].id
            d = Digest()
            # by epoch ms, not by datetime: Python orders two datetimes that share a tzinfo by wall
            # clock and ignores `fold`, which puts the repeated hour at a DST change out of order
            for ms, v in sorted((_ms(row["ts"]), row.get("val")) for row in _rows(oc.his_read(r["id"], rng))):
                if start_ms <= ms < end_ms:
                    d.add(ms, v.val if isinstance(v, oh.Number) else v)
            want, got = d.row(), _held(conn, point_uri(source, ref), start_ms, end_ms)
            sampled.append({"id": ref, "source": want, "held": got, "same": want == got})
    sample_bad = [s for s in sampled if not s["same"]]

    out = {"source": url, "source_id": source, "window": [since.isoformat(), end.isoformat()],
           "pulled": pulled, "pull_seconds": round(pull_s, 1),
           "records": records, "not_carried": NOT_CARRIED,
           "history": {"points": len(his), "samples_held": sum(h["held"]["n"] for h in his),
                       "problems": len(bad), "problem_rows": bad[:50],
                       "independent_sample": {"points": len(sampled), "differ": len(sample_bad),
                                              "rows": sample_bad[:20]}},
           "seconds": round(time.monotonic() - t0, 1)}
    ok = not records["missing"] and not records["differences"] and not bad and not sample_bad
    out["ok"] = ok
    report.parent.mkdir(parents=True, exist_ok=True)
    report.with_suffix(".json").write_text(json.dumps(out, indent=1, default=str))
    report.write_text(_markdown(out))
    return 0 if ok else 1


def _trusted(url: str) -> bool:
    """Whether the ordinary client (requests: certifi, or REQUESTS_CA_BUNDLE) accepts the server's
    certificate: a GET of the url with no credentials; anything but a certificate error counts as yes."""
    import requests

    try:
        requests.get(url, timeout=15, allow_redirects=False).close()
    except requests.exceptions.SSLError:
        return False
    except requests.RequestException:
        pass
    return True


def _complete(grid, filter: str) -> list[dict]:
    """All of a read, or an error: a migration that held part of the site is worse than none."""
    meta = getattr(grid, "meta", None) or {}
    if "incomplete" in meta:
        raise RuntimeError(f"read {filter!r}: the server cut the read short ({meta['incomplete']})")
    return [dict(r) for r in grid]


def _rows(g):
    return g.rows if hasattr(g, "rows") else g


def _markdown(o: dict) -> str:
    r, h = o["records"], o["history"]
    lines = [f"# Migration check: {o['source']}", "",
             f"Result: **{'PASS' if o['ok'] else 'FAIL'}**", "",
             f"- Window: {o['window'][0]} to {o['window'][1]} (UTC); source id `{o['source_id']}`",
             f"- Pulled in {o['pull_seconds']} s; checked in {o['seconds'] - o['pull_seconds']:.1f} s",
             "", "## Records", "",
             f"- Source records (points, equips, sites): {r['source']}",
             f"- Missing here: {len(r['missing'])}" + (f" (first: {', '.join(r['missing'][:5])})" if r["missing"] else ""),
             f"- Tag differences: {r['differences']}", ""]
    if r["by_kind"]:
        lines += ["| tag: kind of difference | records | example |", "|---|---|---|"]
        lines += [f"| {k} | {v['n']} | {v['example']} |" for k, v in r["by_kind"].items()]
        lines.append("")
    lines += ["Not carried, by design (the source server's own state):", ""]
    lines += [f"- `{k}`: {v}" for k, v in o["not_carried"].items()]
    lines += ["", "## History", "",
              f"- Points with history: {h['points']}; samples held: {h['samples_held']:,}",
              (f"- Points whose count, first/last timestamp or value checksum differ from what the source "
              f"returned, or whose count differs from the source's own hisSize: {h['problems']}"),
              (f"- Independent re-read of {h['independent_sample']['points']} points (a second client), "
              f"value for value: {h['independent_sample']['differ']} differ"), ""]
    for b in h["problem_rows"][:20]:
        lines.append(f"- {b['id']} {b.get('dis') or ''}: {b.get('problem')}; source {b['source']}, held {b['held']}")
    return "\n".join(lines) + "\n"
