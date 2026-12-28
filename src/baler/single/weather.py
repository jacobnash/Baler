"""
Weather for single-node Baler: hourly outside air temperature and humidity
per site, from Open-Meteo (no key; free for non-commercial use, see
open-meteo.com/en/terms). SkySpark's weatherExt does the same from its own
station list. Here a site's weather comes from its coordinates: the site's
own `geoCoord`, or a lat/lon set here.

A site marked `weatherSimulated` is skipped: its station's history is
written by something else (the demo writes its simulated outside air there,
so energy baselines see the weather that drove its meter).

Each site with coordinates gets a weather station equip under it with two
points (`weather air temp sensor` and `weather air humidity sensor`), so a
rule, job or chart reads them like any other point:

    oat = his_read(read_all('weather and air and temp'), '2026-12-01')
    degree_days(oat.iloc[:, 0], base=65, kind='heating')     # a daily Series

The first sync backfills 92 days (Open-Meteo's forecast API keeps that
much). After that each sync takes the last 3 days, and resending a sample
changes nothing. `POST /weather/sync {"site", "start": "2025-01-01"}` backfills
further from Open-Meteo's archive. A background loop syncs every
BALER_WEATHER_EVERY_S (default 3600).

    GET  /weather                       sites with coordinates and their sync state
    GET  /weather/site?site=            where one site's weather comes from, what it goes without, and its outdoor air
                                        sensors beside that weather over the last 7 days (#536). Any role
    POST /weather/sites {site, lat, lon, units: metric|imperial}     (admin)
    DELETE /weather/sites/<site ref>                                  (admin)
    POST /weather/sync {site?, start?}                                (admin)
"""

from __future__ import annotations

import os
import re
import threading
import time
from datetime import date, datetime, timezone

import requests

from baler import hisquery
from baler import sparql_terms as sq
from baler.single import write_guard

SOURCE = "open-meteo"  # the actor a fetch writes as ("weather open-meteo")
FORECAST = "https://api.open-meteo.com/v1/forecast"
ARCHIVE = "https://archive-api.open-meteo.com/v1/archive"
UNITS = {"metric": ("celsius", "°C"), "imperial": ("fahrenheit", "°F")}
FIRST_DAYS, AGAIN_DAYS = 92, 3


def _base(kind: str) -> str:
    return os.environ.get("BALER_OPENMETEO_URL" if kind == "forecast" else "BALER_OPENMETEO_ARCHIVE_URL") or (
        FORECAST if kind == "forecast" else ARCHIVE)


def _slug(site_uri: str) -> str:
    return re.sub(r"[^A-Za-z0-9_.-]+", "-", site_uri.split(":", 2)[-1]).strip("-").lower()[:80]


def station_uris(site_uri: str) -> tuple[str, str, str]:
    s = _slug(site_uri)
    return f"urn:equip:weather/{s}", f"urn:point:weather/{s}/temp", f"urn:point:weather/{s}/humidity"


def sites(app) -> list[dict]:
    """Every site with coordinates: set here, or its own geoCoord."""
    from baler import haystack_api as ha

    with app.pool.connection() as conn:
        rows = {r[0]: r for r in conn.execute(
            "SELECT site_uri, lat, lon, units, last_sync, last_ok, last_error, last_samples FROM weather_sites")}
    out = []
    for rec in app.backend.read_filter("site and not weatherSimulated", None):  # its station is written elsewhere
        uri = ha.ref_to_uri(rec["id"].id)
        row = rows.get(uri)
        coord = rec.get("geoCoord")
        lat, lon = (row[1], row[2]) if row else ((coord.lat, coord.lng) if coord is not None and hasattr(coord, "lat")
                                                 else (None, None))
        if lat is None:
            continue
        out.append({"site_ref": rec["id"].id, "site_uri": uri, "dis": rec.get("dis"), "lat": lat, "lon": lon,
                    "units": (row[3] if row else None) or os.environ.get("BALER_WEATHER_UNITS", "metric"),
                    "from": "set" if row else "geoCoord",
                    "last_sync": row[4] if row else None, "last_ok": None if not row or row[5] is None else bool(row[5]),
                    "last_error": row[6] if row else None, "last_samples": row[7] if row else None})
    return out


# ------------------------------------------------------------------ where a site's weather comes from (#536)

SAYS_SOURCE = "Open-Meteo"
KIND_SAYS = {"simulated": "simulated weather, not measured",
             "estimated": "weather estimated by a model for the site's coordinates (" + SAYS_SOURCE + "), not measured"}
LOSES = ("heating and cooling degree days", "an energy baseline that allows for the weather, so a cold month can look like waste",
         "KPIs per degree day")
COMPARE_DAYS, COMPARE_MIN_HOURS = 7, 24


def kind(rec: dict | None, point: str | None) -> str | None:
    """What a site's degree days are read from, when it isn't a measurement: simulated, or estimated by a model.
    `point`: the weather point's id or uri; None for a site with none, or with a station of its own."""
    from baler import haystack_api as ha

    if not point:
        return None
    if "weatherSimulated" in (rec or {}):
        return "simulated"
    return "estimated" if ha.ref_to_uri(point).startswith("urn:point:weather/") else None


def about(app, site: dict) -> dict:
    """One site's weather for its page. `site`: its record. LBNL's Primer on Organizational Use of EMIS (2nd ed.,
    2021) asks that weather feeds be verified before go-live: `compare` is that check."""
    from baler.single import energy

    sid = site["id"].id
    point = energy._weather_by_site(app, [sid]).get(sid)
    rec = (app.backend.read_filter(f"id=={hisquery.ref(point)}", 1) or [None])[0] if point else None
    row = next((s for s in sites(app) if s["site_ref"] == sid), None)
    k = kind(site, point)
    out = {"site": sid, "dis": str(site.get("dis") or sid), "kind": k,
           "source": "simulated" if k == "simulated" else SOURCE if k or row else "station" if point else "none",
           "lat": row and row["lat"], "lon": row and row["lon"], "last_sync": row and row["last_sync"], "last_ok": row and row["last_ok"],
           "last_error": f"it couldn't be read from {SAYS_SOURCE}" if row and row["last_ok"] is False else None,  # its own words are in GET /weather
           "loses": [], "compare": []}
    has = rec is not None and rec.get("hisEnd") is not None
    if not has:
        out["loses"] = list(LOSES)
        out["says"] = "no weather yet: the source hasn't answered" if row else "no weather source"
    else:
        out["says"] = KIND_SAYS.get(k) or f"measured by the site's own weather station ({rec.get('dis') or point})"
        out["dd_not_judged"] = dd_not_judged(site.get("geoCountry"), rec.get("unit"))
        out["compare"] = compare(app, sid, rec)
    return out


def _hours(conn, uri: str, start_ms: int, end_ms: int) -> dict[int, float]:
    """{hour: the mean of the readings within half an hour of it}: the weather's own readings are on the hour."""
    from baler.single import history

    ts, vals = history.read_arrays(conn, uri, start_ms, end_ms)
    by: dict[int, list] = {}
    for t, v in zip(ts.tolist(), history._as_list(vals)):
        if isinstance(v, (int, float)) and not isinstance(v, bool):
            by.setdefault((t + 1_800_000) // 3_600_000, []).append(v)
    return {hour: sum(v) / len(v) for hour, v in by.items()}


def compare(app, sid: str, weather: dict) -> list[dict]:
    """The site's outdoor air temperature sensors against its weather over the last COMPARE_DAYS days, in the
    weather's unit: the mean and the largest hourly difference, over the hours both have."""
    from baler import haystack_api as ha
    from baler.single import units

    end = int(time.time() * 1000)
    start = end - COMPARE_DAYS * 86_400_000
    out = []
    with app.pool.connection() as conn:
        base = _hours(conn, ha.ref_to_uri(weather["id"].id), start, end)
        for p in app.backend.read_filter(f"point and outside and air and temp and sensor and not weather and siteRef=={hisquery.ref(sid)}", None):
            row = {"point": p["id"].id, "dis": str(p.get("dis") or p["id"].id), "unit": weather.get("unit"), "hours": 0,
                   "mean_diff": None, "max_diff": None, "says": None}
            out.append(row)
            try:
                f, off = units.factor(p.get("unit"), weather.get("unit"))
            except units.UnitError as exc:
                row["says"] = str(exc)
                continue
            got = _hours(conn, ha.ref_to_uri(row["point"]), start, end)
            diffs = [got[x] * f + off - base[x] for x in got.keys() & base.keys()]
            row["hours"] = len(diffs)
            if len(diffs) < COMPARE_MIN_HOURS:
                row["says"] = f"only {len(diffs)} hours in the last {COMPARE_DAYS} days have both: too few to compare"
                continue
            row["mean_diff"], row["max_diff"] = round(sum(diffs) / len(diffs), 1), round(max(diffs, key=abs), 1)
    return out


def _ensure_station(app, site_uri: str, dis: str) -> tuple[str, str]:
    from baler import record_edit
    from baler.single import edit

    equip, temp, hum = station_uris(site_uri)
    with edit.lock(app):  # the record lock, as every record write takes
        if not record_edit.exists(app.store, equip):
            record_edit.create_record(app.store, "equip", equip,
                                      {"dis": f"{dis} weather", "tags": {"weatherStation": True}}, site_uri)
        for uri, name, tags in ((temp, "outside air temp", {"temp": True}), (hum, "outside air humidity",
                                                                            {"humidity": True})):
            if not record_edit.exists(app.store, uri):
                # no tz of their own: they take the site's, as every record under a site does (QA tz 12)
                record_edit.create_record(app.store, "point", uri, {"dis": f"{dis} {name}", "tags": {
                    "weather": True, "air": True, "sensor": True, "kind": "Number", **tags}}, equip)
                # his, curVal and unit come from the history written below
            elif _stored(app, uri, "tz") == "UTC":  # made before Dec 22, when they were all UTC
                record_edit.apply_edit(app.store, uri, {"remove": ["tz"]})
    return temp, hum


def _stored(app, uri: str, tag: str):
    from baler.store import HAYSTACK

    rows = list(app.store.query(f"SELECT ?v WHERE {{ {sq.iri(uri)} {sq.iri(HAYSTACK[tag])} ?v }} LIMIT 1"))
    return str(rows[0].v) if rows else None


def fetch(lat: float, lon: float, units: str, start: date | None = None, end: date | None = None,
          past_days: int = AGAIN_DAYS) -> list[tuple[datetime, float | None, float | None]]:
    """[(hour UTC, temp, humidity)] up to now: the forecast API's past days,
    or with `start`, the archive from start to end."""
    params = {"latitude": lat, "longitude": lon, "hourly": "temperature_2m,relative_humidity_2m",
              "temperature_unit": UNITS[units][0], "timezone": "GMT", "timeformat": "unixtime"}
    if start is not None:
        params |= {"start_date": start.isoformat(), "end_date": (end or date.today()).isoformat()}
        url = _base("archive")
    else:
        params |= {"past_days": past_days, "forecast_days": 1}
        url = _base("forecast")
    r = requests.get(url, params=params, timeout=30)
    r.raise_for_status()
    h = r.json()["hourly"]
    now = time.time()
    return [(datetime.fromtimestamp(t, timezone.utc), tv, hv)
            for t, tv, hv in zip(h["time"], h["temperature_2m"], h["relative_humidity_2m"]) if t <= now]


def sync(app, site: dict, start: date | None = None) -> int:
    """Fetch and write one site's weather; returns samples written."""
    from baler.single import history as hist

    unit = UNITS[site["units"]][1]
    temp, hum = _ensure_station(app, site["site_uri"], site.get("dis") or site["site_ref"])
    first = site.get("last_sync") is None
    try:
        rows = fetch(site["lat"], site["lon"], site["units"], start=start,
                     past_days=FIRST_DAYS if first else AGAIN_DAYS)
        out = [(temp, tv, t, unit) for t, tv, _ in rows if tv is not None]
        out += [(hum, hv, t, "%") for t, _, hv in rows if hv is not None]
        # fetched reference data, whoever starts the sync: a restated reading is the fetch's, audited per site
        with app.pool.connection() as conn, hist.writer("machine", f"weather {SOURCE}"):
            hist.write_point_values(conn, out)
        ok, err, n = 1, None, len(out)
    except Exception as exc:  # noqa: BLE001 - recorded on the site, the loop goes on
        ok, err, n = 0, f"{type(exc).__name__}: {exc}"[:500], 0
    with app.pool.connection() as conn:
        conn.execute("INSERT INTO weather_sites (site_uri, lat, lon, units, managed, last_sync, last_ok, last_error, "
                     "last_samples) VALUES (?,?,?,?,0,?,?,?,?) ON CONFLICT (site_uri) DO UPDATE SET "
                     "last_sync=excluded.last_sync, last_ok=excluded.last_ok, last_error=excluded.last_error, "
                     "last_samples=excluded.last_samples",
                     (site["site_uri"], site["lat"], site["lon"], site["units"], time.time(), ok, err, n))
    if err:
        raise RuntimeError(err)
    return n


def sync_all(app) -> dict:
    out = {}
    for s in sites(app):
        try:
            out[s["site_ref"]] = sync(app, s)
        except RuntimeError as exc:
            out[s["site_ref"]] = str(exc)
    return out


def fix_old_tz(app) -> int:
    """At start: weather station points made before Dec 22 carry tz UTC of their own; remove it so they
    read in their site's tz (QA tz 12). A sync would do it too, but the first sync is up to an hour away
    and a simulated station (the demo's) is never synced. Only the station points Baler made are touched."""
    from baler import record_edit
    from baler.store import HAYSTACK

    rows = app.store.query(f"SELECT ?p ?z WHERE {{ ?p <{HAYSTACK}tz> ?z }}")
    uris = sorted({str(r.p) for r in rows if str(r.z) == "UTC" and str(r.p).startswith("urn:point:weather/")})
    from baler.single import edit

    for uri in uris:
        with edit.lock(app):
            record_edit.apply_edit(app.store, uri, {"remove": ["tz"]})
    if uris:
        print(f"weather: {len(uris)} station points now read in their site's tz", flush=True)
    return len(uris)


def start(app) -> None:
    every = float(os.environ.get("BALER_WEATHER_EVERY_S") or 3600)
    try:
        fix_old_tz(app)
    except Exception as exc:  # noqa: BLE001
        print(f"weather: {exc}", flush=True)

    def loop():
        while not app._stop.wait(every):
            try:
                sync_all(app)
            except Exception as exc:  # noqa: BLE001
                print(f"weather: {exc}", flush=True)
    threading.Thread(target=write_guard.machine_target("engine", loop), name="weather", daemon=True).start()


def register(app) -> None:
    from baler import haystack_api as ha
    from baler.single.app import json_body, require, send_json

    @app.route("GET", "/weather")
    def get_weather(h, app, path, query, body):
        claims = require(h, app)
        if claims:
            from baler.single import access

            sc = access.scope(app, claims)
            send_json(h, 200, [s for s in sites(app) if not access.limited(sc) or sc.allows_site(s.get("site_uri"))])

    @app.route("GET", "/weather/site")
    def get_site(h, app, path, query, body):
        claims = require(h, app)
        if not claims:
            return
        from baler.single import access

        uri = ha.ref_to_uri((query.get("site") or [""])[0].lstrip("@"))
        sc = access.scope(app, claims)
        rec = next((r for r in app.backend.read_filter("site", None) if ha.ref_to_uri(r["id"].id) == uri), None)
        if rec is None or (access.limited(sc) and not sc.allows_site(uri)):
            send_json(h, 404, {"error": "no such site"})
            return
        send_json(h, 200, about(app, rec))

    @app.route("POST", "/weather/sites")
    def set_site(h, app, path, query, body):
        if not require(h, app, "admin"):
            return
        req = json_body(h)
        try:
            uri = ha.ref_to_uri(str(req["site"]).lstrip("@"))
            lat, lon = float(req["lat"]), float(req["lon"])
            units = req.get("units") or os.environ.get("BALER_WEATHER_UNITS", "metric")
            if not (-90 <= lat <= 90 and -180 <= lon <= 180) or units not in UNITS:
                raise ValueError
        except (KeyError, TypeError, ValueError):
            send_json(h, 400, {"error": "needs site, lat (-90..90), lon (-180..180), units metric|imperial"})
            return
        if uri not in {s_["site_uri"] for s_ in _all_sites(app)}:
            send_json(h, 404, {"error": "no such site"})
            return
        with app.pool.connection() as conn:
            conn.execute("INSERT INTO weather_sites (site_uri, lat, lon, units, managed) VALUES (?,?,?,?,1) "
                         "ON CONFLICT (site_uri) DO UPDATE SET lat=excluded.lat, lon=excluded.lon, "
                         "units=excluded.units, managed=1", (uri, lat, lon, units))
        send_json(h, 200, next(s_ for s_ in sites(app) if s_["site_uri"] == uri))

    @app.route("DELETE", "/weather/sites/", "/weather/sites/{id}")
    def del_site(h, app, path, query, body):
        if not require(h, app, "admin"):
            return
        uri = ha.ref_to_uri(path.split("/weather/sites/", 1)[1].lstrip("@"))
        with app.pool.connection() as conn:
            n = conn.execute("DELETE FROM weather_sites WHERE site_uri = ?", (uri,)).rowcount
        send_json(h, 200 if n else 404, {"deleted": n} if n else {"deleted": 0, "error": "no such weather site"})

    @app.route("POST", "/weather/sync")
    def do_sync(h, app, path, query, body):
        if not require(h, app, "admin"):
            return
        req = json_body(h) if h.headers.get("Content-Length") not in (None, "0") else {}
        want = req.get("site")
        start_d = None
        if req.get("start"):
            try:
                start_d = date.fromisoformat(str(req["start"]))
            except ValueError:
                send_json(h, 400, {"error": "start is YYYY-MM-DD"})
                return
        out = {}
        for s_ in sites(app):
            if want and s_["site_ref"] != str(want).lstrip("@"):
                continue
            try:
                out[s_["site_ref"]] = {"ok": True, "samples": sync(app, s_, start=start_d)}
            except RuntimeError as exc:
                out[s_["site_ref"]] = {"ok": False, "error": str(exc)}
        send_json(h, 200 if out or not want else 404, out)


def _all_sites(app) -> list[dict]:
    from baler import haystack_api as ha

    return [{"site_uri": ha.ref_to_uri(r["id"].id)} for r in app.backend.read_filter("site", None)]


# Degree-day bases by jurisdiction (the site's geoCountry, ISO 3166 alpha-2), in one place (rule-engine audit,
# orchestrator 08a/10a): the base is each jurisdiction's convention, not one value. Before, the energy summary
# took 65 °F or 18 °C by whether the weather point's unit had an "F" in it, and the scripting helper 18 °C by
# default: a guess either way. A site whose jurisdiction isn't here gets no degree days ("degree-day base
# unknown"), not a guess.
# TODO(engine-rules.md rule 1): a dated coefficient table keyed by jurisdiction (and programme: ENERGY STAR,
# CIBSE TM41, SMHI), each row with its source and the date it applies from, not this constant.
# Only bases with a primary [P] source are here: Canada's 18 °C had none and was removed (review round 2), so a
# Canadian site is "degree-day base unknown" until one is recorded.
DD_BASES = {"US": {"value": 65.0, "unit": "°F", "source": "NOAA / ASHRAE convention"},
            "GB": {"value": 15.5, "unit": "°C", "source": "CIBSE TM41 / UK Met Office convention"}}
# Jurisdictions whose base is known but whose method isn't plain subtraction, not yet implemented: not judged with
# their own reason, never "unknown" and never computed as if the base were enough.
# Sweden (todo/mandates 09a, SMHI primary): base 17 °C with monthly cut-offs April to October, normal period
# 1991-2020. PENDING: confirm SMHI still uses these cut-offs today, and their values, before implementing.
DD_METHOD_PENDING = {"SE": {"value": 17.0, "unit": "°C", "source": "SMHI (todo/mandates 09a)",
                            "why": "degree-day method not yet implemented (SE): SMHI's 17 °C base with monthly "
                                   "cut-offs April to October, not plain subtraction"}}
DD_BASE = DD_BASES["US"]  # a KPI definition that names no base uses each site's jurisdiction's (kpis.view_of)
_COUNTRY = {"USA": "US", "UNITED STATES": "US", "UK": "GB", "UNITED KINGDOM": "GB", "GREAT BRITAIN": "GB",
            "SWE": "SE", "SWEDEN": "SE", "SVERIGE": "SE"}
UNKNOWN_BASE = "degree-day base unknown: the site has no known jurisdiction (geoCountry)"


def jurisdiction(country) -> str | None:
    """The DD_BASES (or DD_METHOD_PENDING) key for a site's geoCountry ("US", "GB", "United Kingdom"...), or None."""
    c = str(country or "").strip().upper()
    c = _COUNTRY.get(c, c)
    return c if c in DD_BASES or c in DD_METHOD_PENDING else None


def dd_base_for(country, unit: str | None) -> float | None:
    """The site's jurisdiction's base in a temperature unit (from the unit tag itself, °F, °C, K): None if the
    jurisdiction isn't known, its method isn't implemented (dd_not_judged says which), or the unit isn't a
    temperature."""
    from baler.single import units

    j = jurisdiction(country)
    if j is None or j not in DD_BASES or not unit or units.dimension(unit) != "temperature":
        return None
    b = DD_BASES[j]
    return round(float(units.convert(b["value"], b["unit"], unit)), 2)


def dd_not_judged(country, unit: str | None = "°F") -> str | None:
    """Why a site gets no degree days ("not judged: <this>"), or None when dd_base_for gives a base."""
    from baler.single import units

    j = jurisdiction(country)
    if j is None:
        said = country.strip() if isinstance(country, str) else ""  # the record's own country is said (#496)
        return f"degree-day base unknown: Baler has none for this site's country (geoCountry {said})" if said else UNKNOWN_BASE
    if j in DD_METHOD_PENDING:
        return DD_METHOD_PENDING[j]["why"]
    if not unit or units.dimension(unit) != "temperature":
        return "degree-day base unknown: the weather point has no temperature unit"
    return None


def degree_days(temps, base: float | None = None, kind: str = "heating", unit: str | None = None,
                country: str | None = None):
    """Daily degree days from a temperature Series (any interval): the day's
    mean against `base`, or the base of `country`'s jurisdiction (DD_BASES)
    in `unit`, the temperatures' unit. heating: max(base - mean, 0); cooling:
    max(mean - base, 0). A daily Series, in the Series' own time zone."""
    if kind not in ("heating", "cooling"):
        raise ValueError("kind is heating or cooling")
    if base is None:
        base = dd_base_for(country, unit)
        if base is None:
            why = dd_not_judged(country, unit) if country else "degree-day base unknown"
            raise ValueError(f"{why}: give base=, or country= (one of {', '.join(DD_BASES)}) and unit= (the "
                             "temperatures' unit)")
    daily = temps.resample("1D").mean().dropna()
    dd = (base - daily) if kind == "heating" else (daily - base)
    return dd.clip(lower=0).rename(f"{kind} degree days (base {base:g})")

