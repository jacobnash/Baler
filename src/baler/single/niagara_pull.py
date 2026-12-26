"""A Haystack source that turns out to be a Niagara station with nhaystack: records and history into
single-node, the way baler.single.pull does for Haxall or SkySpark, with what nhaystack needs.

baler.single.pull.run asks `probe` first; when the server says it is Niagara (about's productName,
or moduleName nhaystack: nhaystack server/NHServer.java:84-95) the pull goes through here instead:

- sign-in: Haystack SCRAM where the station offers it, HTTP Basic where it answers like Niagara AX or an
  N4 whose web service takes Basic only (baler.single.niagara.NHaystack.login);
- discovery: `read point` *and* the nav trees (sep:/ and his:/; the component tree only when `read point`
  fails), because most stations carry no site or equip tags (nhaystack readme §2.1-2.2: points come from
  every ControlPoint and History whatever their tagging);
- every identification field the station gives is kept on the record: nhaystack's own tags (navName, dis,
  axType, n4SlotPath/axSlotPath, n4HistoryId/axHistoryId, axHistoryRef, enum, unit, minVal/maxVal/precision,
  hisInterpolate, actions), plus where the slot path puts the point (niagaraParent, niagaraNetwork,
  niagaraDevice) and its original name (niagaraName);
- history: by date ranges, which nhaystack reads in the point's own tz (a dateTime range in any other tz is
  refused: haystack-java HServer.java:327-328), from each point's checkpoint, so each run reads what is new;
  a point with no tz tag can't be read at all (HServer.java:302-306) and is listed, not fatal;
- late uploads (a JACE that sends a Supervisor its history a day late): each run reads every point again from
  its checkpoint less the source's overlap; once a day (`recheck`) the last `recheck_days` days are counted per
  point and day on the station against what is held, and the days that grew are written again;
- points that carry only nhaystack's own tags get Baler's tag suggestions in the report, labelled as
  suggestions: nothing is applied;
- an id that vanished while another appeared with the same history is reported as a likely rename (ids are
  the slot path, nhaystack readme §6, so renaming a slot gives the point a new id). Only possible when the
  station shows linked histories (axHistoryRef, NHaystackService showLinkedHistories, default off); the
  report says so when it doesn't.

Tested only against stand-ins built from public sources (tests/niagara_standins.py)."""

from __future__ import annotations

import json
import os
import time
import urllib.parse
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from zoneinfo import ZoneInfo, available_timezones

from baler.single import niagara as N
from baler.single import write_guard

HIS_WINDOW_DAYS = 30
RECHECK_EVERY_S = 86400
RECHECK_REQUESTS = 500  # hisReads a daily re-check may send, per source
RECHECK_SECONDS = 60  # and how long it may take after its first point; the rest the next day, from the cursor
PIN_HOW = ("If the station's owner confirms this fingerprint, an admin can accept it for this source "
           "(POST /sources/<id>/pin {\"fingerprint\": ...}).")
OVERLAP_S = int(os.environ.get("BALER_PULL_OVERLAP_S", "3600"))
DERIVED = ("niagaraParent", "niagaraNetwork", "niagaraDevice", "niagaraName")


def is_niagara(about: dict) -> bool:
    return str(about.get("productName") or "").startswith("Niagara") or about.get("moduleName") == "nhaystack"


def probe(url: str, user: str, password: str, tls_pin: str | None = None, refused: list | None = None):
    """(client, about) when `url` is an nhaystack station, else None (and the ordinary pull goes on).
    It runs before every Haystack pull, SkySpark and Haxall included (a sign-in and an `about`), so
    whatever goes wrong in it, of any kind, means "not Niagara": it must never stop an ordinary pull.
    A refused certificate (tlspin.CertRefused) is no exception when the source has no accepted certificate:
    the ordinary client may trust what the system store doesn't (requests uses certifi, or
    REQUESTS_CA_BUNDLE), so it decides; the refusal is put in `refused` for pull.run to show, fingerprint
    and all, if that client refuses it too. With an accepted certificate, a refusal (a changed
    certificate) is raised: nothing else would check that pin."""
    try:
        c = N.NHaystack(url, user, password, N.Http(url.rstrip("/"), N.Guard(read_only=True, watches=False), tls_pin=tls_pin,
                                                     tls_how=PIN_HOW))
        c.login()
        about = c.about()
    except N.tlspin.CertRefused as exc:
        if tls_pin:
            raise
        if refused is not None:
            refused.append(exc)
        return None
    except Exception:  # noqa: BLE001 - see above: the ordinary pull decides what is wrong
        return None
    return (c, about) if is_niagara(about) else None


_ZONES: dict[str, str] = {}


def zone(tz: str | None):
    """A Haystack tz name (the city, New_York) as a zoneinfo; None if it isn't one."""
    if not tz:
        return None
    if not _ZONES:
        # posix/ and right/ are copies of the database (right/ counts leap seconds: 27 s off); sorted, so the
        # same name always gives the same zone
        for k in sorted(available_timezones()):
            if not k.startswith(("posix/", "right/")):
                _ZONES.setdefault(k.rsplit("/", 1)[-1], k)
        _ZONES["UTC"] = "UTC"
    key = _ZONES.get(tz)
    return ZoneInfo(key) if key else None


def typed(v):
    """A decoded value as the importer takes it (openhay types, so units and refs stay typed)."""
    import openhay as oh

    if v is N.MARKER:
        return oh.MARKER
    if isinstance(v, N.Ref):
        return oh.Ref(v.id, v.dis)
    if isinstance(v, N.Num):
        return oh.Number(v.val, v.unit)
    if isinstance(v, N.DT):
        z = zone(v.tz)
        dt = datetime.fromtimestamp(v.epoch, timezone.utc)
        return dt.astimezone(z) if z else dt
    if isinstance(v, list):
        return [typed(x) for x in v]
    if isinstance(v, dict):
        return {k: typed(x) for k, x in v.items()}
    return str(v) if isinstance(v, N.Unknown) else v


def identification(rec: dict) -> dict:
    """Where the point sits and its original name, from its slot path (or history id)."""
    slot = rec.get("n4SlotPath") or rec.get("axSlotPath")
    out = dict(N.slot_parts(slot)) if isinstance(slot, str) else {}
    src = slot if isinstance(slot, str) else rec.get("n4HistoryId") or rec.get("axHistoryId")
    if isinstance(src, str) and src.strip("/"):
        last = src.rstrip("/").rsplit("/", 1)[-1]
        out["niagaraName"] = urllib.parse.unquote(last.replace("$", "%"))
    return out


def untagged(rec: dict) -> bool:
    """Nothing on it but what nhaystack made up: nobody has tagged this point."""
    return not (set(rec) - N.NHAYSTACK_AUTO_TAGS - set(DERIVED) - {"siteRef", "equipRef"})


def suggestions(recs: dict[str, dict], source: str, n: int = 3) -> dict[str, dict]:
    """Baler's deterministic tag suggestions (model_step.candidates: the Brick classes whose names the
    label, unit and markers best explain) for each untagged point. Suggestions only."""
    from baler import brick_vocab, model_step

    vocab = brick_vocab.load()
    out = {}
    for rid, r in recs.items():
        if not untagged(r):
            continue
        label = str(r.get("n4SlotPath") or r.get("axSlotPath") or r.get("n4HistoryId") or r.get("navName") or rid)
        unit = r.get("unit")
        ev = model_step.Evidence(uri=f"urn:point:haystack/{source}/{rid}", kind="point", label=label.split("slot:", 1)[-1],
                                 markers=sorted(k for k, v in r.items() if v is N.MARKER and k in ("his", "cur", "writable")),
                                 values={k: str(v) for k, v in (("unit", unit), ("dis", r.get("dis"))) if v})
        cands = model_step.candidates(ev, vocab, n)
        if cands:
            tags = sorted(t.lower() for t in vocab.effective_tags(cands[0]) if t != "Point")
            out[rid] = {"suggested_brick_classes": cands, "suggested_tags": tags,
                        "label": label, "note": "a suggestion from the point's name and unit; not applied"}
    return out


def _history(c: N.NHaystack, store, conn, topic: str, rid: str, start: float, end: float) -> tuple[int, float | None]:
    """(samples written, the newest sample's time). The checkpoint is the newest sample, not the clock:
    a station's clock, or a JACE's late upload, can put a sample behind the time Baler asked."""
    from baler.ingest import ingest_readings

    n, t, last = 0, start, None
    while t < end:
        w_end = min(t + HIS_WINDOW_DAYS * 86400, end)
        rows = c.his_read(rid, N.date_range(t, w_end))
        # windows meet at w_end: a sample there belongs to the window it ends, not the next one too
        got = [(topic, v, ts) for ts, v in rows if (t <= ts if t == start else t < ts) and ts <= w_end
               and v is not None and not isinstance(v, N.Unknown)]
        if got:
            n += ingest_readings(store, conn, got)
            last = max(last or 0, max(ts for _, _, ts in got))
        t = w_end
    return n, last


def _midnight(d: date, z) -> float:
    return datetime(d.year, d.month, d.day, tzinfo=z).timestamp()


def recheck(app, c: N.NHaystack, recs: dict, source: str, since: datetime, days: int, state_file: Path) -> dict:
    """The daily re-check for late uploads. Once every RECHECK_EVERY_S (the first a day after the first
    pull), for each point with a history, from where the last one stopped: one hisRead of the last `days`
    whole days in the point's own tz (a date range, which nhaystack reads in that tz), its samples counted
    per day against what is held. The samples of a day with more on the station than here are written
    (idempotent by time); a day that hasn't grown is not written. At most RECHECK_REQUESTS hisReads a run;
    the points past that are checked the next day. Counting a day needs its samples (nhaystack has no count
    op), so one request a point brings the whole window, rather than one a day."""
    from baler.ingest import ingest_readings, topic_to_point_uri
    from baler.single import fieldconn
    from baler.single import history as hist

    try:
        prev = json.loads(state_file.read_text()) if state_file.exists() else None
        prev = prev if isinstance(prev, dict) and isinstance(prev.get("at"), (int, float)) else None
    except (OSError, ValueError):  # unreadable: started afresh (the first re-check a day from now)
        prev = None
    now = time.time()
    out = {"ran": False, "days": days, "bound": RECHECK_REQUESTS, "reread": [], "notes": []}
    if not days:
        out["summary"] = "daily re-check off"
        return out
    if prev is None or now - prev.get("at", 0) < RECHECK_EVERY_S:
        if prev is None:
            _write_state(state_file, {"at": now, "cursor": 0})
        out["next_at"] = (prev or {}).get("at", now) + RECHECK_EVERY_S
        out["summary"] = (prev or {}).get("summary") or "the first re-check is a day after the first pull"
        return out
    pts = sorted(rid for rid, r in recs.items() if "his" in r and zone(r.get("tz")) is not None)
    out.update(ran=True, histories=len(pts), checked=0, requests=0)
    start = int(prev.get("cursor") or 0) % max(1, len(pts))
    order, cursor, t0 = pts[start:] + pts[:start], 0, time.monotonic()
    with app.pool.connection() as conn:
        for i, rid in enumerate(order):
            over = i > 0 and time.monotonic() - t0 > RECHECK_SECONDS
            if out["requests"] >= RECHECK_REQUESTS or over:
                cursor = (start + i) % len(pts)
                why = f"at most {RECHECK_SECONDS} s" if over else f"at most {RECHECK_REQUESTS} hisReads"
                out["notes"].append(f"{len(pts) - i} points left for the next re-check ({why} a day)")
                break
            z = zone(recs[rid].get("tz"))
            today = datetime.now(z).date()
            first = max(today - timedelta(days=days), since.astimezone(z).date())
            if first >= today:
                continue
            lo, hi = _midnight(first, z), _midnight(today, z)
            out["requests"] += 1
            try:
                rows = c.his_read(rid, f"{first.isoformat()},{(today - timedelta(days=1)).isoformat()}")
            except N.ServerError as exc:
                out["notes"].append(f"{rid}: {str(exc)[:160]}")
                continue
            out["checked"] += 1
            station: dict[str, dict] = {}
            for ts, v in rows:  # what the pull would have written: the same filter as _history
                if lo <= ts < hi and v is not None and not isinstance(v, N.Unknown):
                    station.setdefault(datetime.fromtimestamp(ts, z).date().isoformat(), {})[ts] = v
            topic = f"haystack/{source}/{rid}"
            held_ts, _ = hist.read_arrays(conn, str(topic_to_point_uri(topic)), round(lo * 1000), round(hi * 1000))
            here: dict[str, int] = {}
            for ms in held_ts.tolist():
                d = datetime.fromtimestamp(ms / 1000, z).date().isoformat()
                here[d] = here.get(d, 0) + 1
            for d, got in sorted(station.items()):
                if len(got) > here.get(d, 0):
                    out["reread"].append({"point": rid, "day": d, "station": len(got), "held": here.get(d, 0)})
                    ingest_readings(app.store, conn, [(topic, v, ts) for ts, v in sorted(got.items())])
    out["summary"] = fieldconn.recheck_text(out)
    _write_state(state_file, {"at": now, "cursor": cursor, "summary": out["summary"]})
    return out


def _write_state(path: Path, obj: dict) -> None:
    """Whole or not at all: a temporary file, then a rename over the old one."""
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(json.dumps(obj))
    os.replace(tmp, path)


@write_guard.as_machine("source")  # what its server or device says (write_guard)
def run(app, c: N.NHaystack, about: dict, source: str, since: datetime, report: Path, overlap_s: int | None = None,
        recheck_days: int = 7) -> int:
    from baler.haystack_import import import_records
    from baler.haystack_pull_state import get_checkpoint, set_checkpoint
    from baler.ingest import topic_to_point_uri

    t0 = time.monotonic()
    notes: list[str] = []
    recs = N.discover(c, max_nav=2000, notes=notes)
    try:
        others = [r for r in c.read("site or equip") if isinstance(r.get("id"), N.Ref) and "point" not in r]
    except N.ServerError as exc:
        others = []
        notes.append(f"read site or equip: {exc}")
    for r in recs.values():
        r.update({k: v for k, v in identification(r).items() if k not in r})
    rows = [typed(r) for r in others] + [typed(r) for r in recs.values()]
    from baler.single.edit import (
        ROUTE_TAGS,  # a station's points keep what they are, never this node's route (pull.py)
    )

    rows = [{k: v for k, v in r.items() if k not in ROUTE_TAGS} for r in rows]
    counts = import_records(app.store, rows, source)

    # a likely rename: an id gone, another new, the same history behind both
    ids_file = report.with_suffix(".niagara-ids.json")
    before = json.loads(ids_file.read_text()) if ids_file.exists() else {}

    def his_key(r):
        h = r.get("axHistoryRef")
        return h.id if isinstance(h, N.Ref) else (r.get("n4HistoryId") or r.get("axHistoryId"))
    now_ids = {rid: {"his": his_key(r), "slot": r.get("n4SlotPath") or r.get("axSlotPath")} for rid, r in recs.items()}
    renamed = []
    # a point's history is named on it only with showLinkedHistories on (axHistoryRef; default off,
    # BNHaystackService.java:50): otherwise nothing ties a renamed point's new id to its old one
    linked_shown = any(isinstance(r.get("axHistoryRef"), N.Ref) for r in recs.values())
    with_his = sum(1 for rid, r in recs.items() if "his" in r and not rid.startswith("H."))
    rename_note = None if linked_shown or not with_his else (
        f"renames of the {with_his} points with a history can't be detected: the station doesn't show linked histories "
        "(NHaystackService showLinkedHistories is off, its default), so no point names its history. A renamed point "
        "arrives as a new point and its history under the new id.")
    for old, o in before.items():
        if old in now_ids or not o.get("his"):
            continue
        new = next((rid for rid, x in now_ids.items() if rid not in before and x["his"] == o["his"]), None)
        if new:
            renamed.append({"was": old, "now": new, "history": o["his"],
                            "note": "the slot was renamed or moved: a new point here; its history continues under the new id"})
    report.parent.mkdir(parents=True, exist_ok=True)
    ids_file.write_text(json.dumps(now_ids, indent=1))

    end = time.time()
    warnings: dict[str, str] = {}
    his_points, samples = 0, 0
    with app.pool.connection() as conn:
        for rid, r in sorted(recs.items()):
            if "his" not in r:
                continue
            topic = f"haystack/{source}/{rid}"
            key = str(topic_to_point_uri(topic))
            cp = get_checkpoint(conn, key)
            ov = OVERLAP_S if overlap_s is None else overlap_s
            begin = max(since.timestamp(), cp - ov) if cp is not None else since.timestamp()
            try:
                n, last = _history(c, app.store, conn, topic, rid, begin, end)
            except N.ServerError as exc:
                warnings[rid] = str(exc)
                continue
            samples += n
            if last is not None and (cp is None or last > cp):
                set_checkpoint(conn, key, last)
            his_points += 1
    try:  # the pull went well: a re-check that fails is said, and tried again the next day
        late = recheck(app, c, recs, source, since, recheck_days, report.with_suffix(".recheck.json"))
    except Exception as exc:  # noqa: BLE001 - recorded in the report and the source's status
        late = {"ran": False, "failed": True, "days": recheck_days, "summary": f"re-check failed: {type(exc).__name__}: {exc}"[:300]}
    sugg = suggestions(recs, source)
    out = {"source": c.base, "source_id": source, "station": {k: N.plain(v) for k, v in about.items()},
           "sign_in": c.method, "window": [since.isoformat(), datetime.fromtimestamp(end, timezone.utc).isoformat()],
           "pulled": {"records": counts, "history_points": his_points, "samples": samples},
           "discovery": {"points": len(recs), "sites_equips": len(others), "notes": notes},
           "history_problems": warnings, "recheck": late, "renamed": renamed, "rename_detection": rename_note or "by each point's axHistoryRef", "untagged_points": len(sugg), "suggestions": sugg,
           "unknown_values": sorted(set(c.unknown))[:50], "seconds": round(time.monotonic() - t0, 1), "ok": True,
           "tested": "against stand-ins built from public sources only"}
    report.with_suffix(".json").write_text(json.dumps(out, indent=1, default=str))
    report.write_text(markdown(out))
    return 0


def markdown(o: dict) -> str:
    st = o["station"]
    lines = [f"# Niagara (nhaystack) pull: {o['source']}", "",
             f"- Station: {st.get('productName')} {st.get('productVersion')}, nhaystack {st.get('moduleVersion')}",
             f"- Sign-in: {o['sign_in']}",
             f"- Window: {o['window'][0]} to {o['window'][1]}",
             f"- Points found (read and nav): {o['discovery']['points']}; sites and equips: {o['discovery']['sites_equips']}",
             f"- Records imported: {o['pulled']['records']}",
             f"- History: {o['pulled']['history_points']} points, {o['pulled']['samples']} samples this run",
             f"- Took {o['seconds']} s", ""]
    if o["discovery"]["notes"]:
        lines += ["Discovery notes:", "", *[f"- {n}" for n in o["discovery"]["notes"]], ""]
    rc = o.get("recheck") or {}
    if rc.get("ran"):
        lines += ["## Late uploads (the daily re-check)", "",
                  f"- {rc['summary']} (the last {rc['days']} days, at most {rc['bound']} hisReads a day)",
                  *[f"- `{r['point']}` {r['day']}: {r['station']} samples on the station, {r['held']} held before" for r in rc["reread"][:50]],
                  *[f"- {n}" for n in rc["notes"][:20]], ""]
    elif rc.get("summary"):
        lines += [f"Late uploads: {rc['summary']}", ""]
    if o["history_problems"]:
        lines += ["## History not read", "", *[f"- `{k}`: {v}" for k, v in o["history_problems"].items()], ""]
    if o["renamed"]:
        lines += ["## Likely renamed (new id, same history)", "", *[f"- `{r['was']}` is now `{r['now']}`" for r in o["renamed"]], ""]
    if not o["rename_detection"].startswith("by "):
        lines += ["## Renames", "", o["rename_detection"], ""]
    lines += ["## Tag suggestions (suggestions only: nothing was applied)", "",
              (f"{o['untagged_points']} points carry only the tags nhaystack makes up. For each, the Brick classes its "
              "name and unit suggest, best first, and that class's tags:"), ""]
    for rid, s in list(o["suggestions"].items())[:200]:
        lines.append(f"- `{rid}`: {', '.join(s['suggested_brick_classes'])} (tags: {' '.join(s['suggested_tags'])})")
    lines += ["", "Tested against stand-ins built from public sources only, never against a real station."]
    return "\n".join(lines) + "\n"
