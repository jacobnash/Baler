"""One place a range becomes dates and times (QA B5).

Every figure Baler shows for a period - energy, fault hours, dashboard tiles,
the analysis views - resolves its range here, in the sites' own time zone,
so two tiles side by side on one dashboard cover the same hours. The named
ranges are defined once, in hisquery._date_span, and match Haxall's
DateSpan: today, yesterday, thisWeek/lastWeek (ISO weeks), pastWeek (the
last 7 days and today), thisMonth/lastMonth (calendar months), pastMonth
(the last 30 days and today), thisQuarter/lastQuarter, thisYear/lastYear,
pastYear (this date a year ago through today), a date, a month, a year, or
`a..b`.

The answer carries the resolved dates, so a page shows "pastMonth
(2026-11-22 to 2026-12-22)" and nobody has to guess what the word meant.

Zone: the sites' zone when they share one (`tz` tag); for sites in different
zones, or none given, the install's (BALER_TZ, default UTC). A range never
reaches past now, and one that starts after now is empty (start == end):
nothing in the future has happened (QA B7).
"""

from __future__ import annotations

import functools
from datetime import datetime, timedelta, timezone


@functools.lru_cache(maxsize=128)
def _clock(zone: str) -> tuple:
    """What a zone's clock does from 2000 to 2037: each change, to the second, with the offset and name after it."""
    from zoneinfo import ZoneInfo

    z = ZoneInfo(zone)

    def at(t):
        d = datetime.fromtimestamp(t, z)
        return d.utcoffset(), d.tzname()
    t, end, step = 946_684_800, 2_145_916_800, 7 * 86400
    out = [(t, *at(t))]
    while t < end:
        lo, hi = t, t + step
        if at(hi) != out[-1][1:]:
            while hi - lo > 1:
                mid = (lo + hi) // 2
                lo, hi = (mid, hi) if at(mid) == out[-1][1:] else (lo, mid)
            out.append((hi, *at(hi)))
        t += step
    return tuple(out)


def clocks(zones) -> dict[str, str]:
    """{zone: one name for its clock}: zones are the same by their rules, not their names (#607), so US/Eastern and
    America/New_York get one name."""
    first: dict = {}
    return {z: first.setdefault(_clock(z), z) for z in sorted(zones)}


def shared(zones) -> str | None:
    """The one zone these zones' clocks share, or None (chart.js sharedZone is the pages' own)."""
    zones = set(zones)
    names = set() if None in zones else set(clocks(zones).values())
    return names.pop() if len(names) == 1 else None


def record_zone(app, rec) -> str:
    """The zone a record's times are shown in (#607): its site's, whatever tz tag of its own it carries (a derived
    point can hold the install's); the sites' shared one, else the install's, for a record of no site."""
    from baler import haystack_api as ha
    from baler.single import findings as fx

    site = (rec.get("id") if "site" in rec else rec.get("siteRef")) if rec else None
    return fx.site_tz(app, ha.ref_to_uri(site.id) if getattr(site, "id", None) else None)


def zone_of(app, sites: list[str] | None = None, point: str | None = None) -> str:
    """The IANA zone a range is read in: the sites' when they share one, a point's own, else the install's."""
    import openhay as oh

    from baler import haystack_api as ha

    ids = [point] if point else list(sites or [])
    if not ids:
        ids = [r["id"].id for r in app.backend.read_filter("site", None)]
    recs = app.backend.read_ids([oh.Ref(ha.uri_to_ref(i) if i.startswith("urn:") else i) for i in ids]) if ids else []
    zones = {r.get("tz") if r else None for r in recs}
    names = {z if isinstance(z, str) else ha.DEFAULT_TZ for z in zones} or {ha.DEFAULT_TZ}
    if len(names) == 1:
        return ha._iana(names.pop())
    try:
        one = shared(ha._iana(z) for z in names)
    except Exception:  # noqa: BLE001 - a name no zone has: they don't share one
        one = None
    return one or ha._iana(ha.DEFAULT_TZ)


def resolve(app, rng: str, sites: list[str] | None = None, point: str | None = None,
            now: datetime | None = None) -> dict:
    """{"label", "tz", "start", "end" (epoch seconds), "first", "last" (dates, inclusive), "dates" (first..last),
    "partial" (the range runs past now)}. Raises hisquery.HisQueryError for a range it can't read."""
    from baler import hisquery

    tz = zone_of(app, sites, point)
    now = now or datetime.now(timezone.utc)
    span = hisquery.resolve_span(rng, now, tz)
    start, end = span.start.timestamp(), span.end.timestamp()
    stop = min(end, now.timestamp())
    stop = max(stop, start)  # a future range is empty, never negative
    first = span.start.date()
    last = (span.end - timedelta(days=1)).date()
    return {"label": rng, "tz": tz, "start": start, "end": stop, "first": first.isoformat(), "last": last.isoformat(),
            "dates": f"{first.isoformat()}..{last.isoformat()}", "partial": end > now.timestamp()}


def resolve_sites(app, rng: str, sites: list[str] | None = None, now: datetime | None = None) -> dict:
    """The range for each site in its own zone (QA B5): a site's "yesterday" is its own local day, so a
    portfolio over several zones reads each site over its own day and adds the results. One site, or
    sites sharing a zone: as resolve(). Mixed zones: "tz" is None, "zones" lists them, "start"/"end" span
    every site's range (for reading), and "sites" maps each site to its own resolve()."""
    now = now or datetime.now(timezone.utc)
    ids = list(sites or []) or [r["id"].id for r in app.backend.read_filter("site", None)]
    per = {sid: resolve(app, rng, [sid], now=now) for sid in ids}
    zones = sorted({p["tz"] for p in per.values()})
    one = shared(zones)
    if one or not zones:
        out = resolve(app, rng, sites, now=now) if not per else {**next(iter(per.values())), "tz": one}
        out["sites"] = per
        out["zones"] = zones
        return out
    dates = sorted({(p["tz"], p["first"], p["last"]) for p in per.values()})
    same = len({(f, la) for _, f, la in dates}) == 1
    first, last = dates[0][1], dates[0][2]
    start = min(p["start"] for p in per.values())
    # a site whose range hasn't begun reads nothing: its empty window mustn't stretch the span (QA regression 9:
    # a future month read 05:00 to 06:00 UTC, New York's midnight to Chicago's)
    live = [p["end"] for p in per.values() if p["end"] > p["start"]]
    return {"label": rng, "tz": None, "zones": zones, "per_site": True,
            "note": (f"sites in {len(zones)} time zones: each is read over its own local range (sites); start and "
                     "end span them all, in UTC"),
            "start": start, "end": max(live) if live else start,
            "first": first if same else min(d[1] for d in dates), "last": last if same else max(d[2] for d in dates),
            "dates": f"{first}..{last}" if same else "; ".join(f"{z}: {f}..{la}" for z, f, la in dates),
            "partial": any(p["partial"] for p in per.values()), "sites": per}


def iso(ts: float | None, tz: str | None = None) -> str | None:
    """Epoch seconds as ISO 8601 with its offset, in `tz` (else UTC): every time the API gives out (QA B10)."""
    from zoneinfo import ZoneInfo

    if ts is None:
        return None
    return datetime.fromtimestamp(ts, ZoneInfo(tz) if tz else timezone.utc).isoformat()


def public(resolved: dict | None) -> dict | None:
    """A resolve()/resolve_sites() answer for the API: start and end as ISO 8601 with offset (each site's in
    its own zone), the epoch seconds kept as start_ts and end_ts."""
    if not resolved:
        return resolved
    out = dict(resolved)
    zone = resolved.get("tz")
    out.update(start=iso(resolved["start"], zone), end=iso(resolved["end"], zone),
               start_ts=resolved["start"], end_ts=resolved["end"])
    if "sites" in resolved:
        out["sites"] = {k: public({kk: vv for kk, vv in v.items()}) for k, v in resolved["sites"].items()}
    return out
