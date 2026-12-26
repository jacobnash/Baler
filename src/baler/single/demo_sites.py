"""Two more demo sites, so portfolio views have something to compare (QA B11):
an office in Chicago and a school in Toronto, each with its own time zone,
tariff, area unit and planted faults. The school's tariff is in Canadian
dollars, so a portfolio cost is in two currencies and must say so instead
of adding them.

The hospital (baler.single.demo) is left exactly as it was: these sites
have their own simulation and random draws, so its history doesn't change
by a sample.

* Demo Office (d2), America/Chicago, 40,000 ft²: three rooftop units
  (cooling above 58 °F outside, gas heat below 50 °F, ventilation between),
  weekdays 07:00 to 18:00 with fans from 06:00; USD, energy on peak and off
  peak, demand over 30 minutes.
* Demo School (d3), America/Toronto, 5,500 m²: two air handlers with an
  economizer (the hospital's sequence, smaller), weekdays 07:30 to 16:00 in
  term, fans from 06:30, closed for the winter and March breaks and the
  summer; CAD.

Each has a meter (kW and a kWh register) and its own weather station fed
the simulated outside air, as the hospital does.

    from baler.single import demo_sites
    demo_sites.build(app)      # records, a year of history, tariffs
"""

from __future__ import annotations

from datetime import datetime, timezone

import numpy as np
import pandas as pd

from baler.single.demo import AHU, METER, STEP_MIN, YEAR, M, _lag, _q, _ref, _walk

SEED = 11
RTU = [("dat", "Discharge Air Temp", "Number", "°F", "discharge air temp sensor"),
       ("datsp", "Discharge Air Temp Setpoint", "Number", "°F", "discharge air temp sp"),
       ("sfs", "Supply Fan Status", "Bool", None, "discharge air fan run sensor"),
       ("heat", "Heating Command", "Bool", None, "heat cmd"),
       ("cool", "Cooling Command", "Bool", None, "cool cmd"),
       ("zat", "Zone Air Temp", "Number", "°F", "zone air temp sensor"),
       ("zatsp", "Zone Air Temp Setpoint", "Number", "°F", "zone air temp sp"),
       ("occ", "Occupied", "Bool", None, "occupied sensor")]

SITES = [
    {"bid": "d2", "dis": "Demo Office", "tz": "Chicago", "iana": "America/Chicago", "city": "Chicago", "country": "US",
     "area": _q(40000, "ft²"), "kind": "office", "units": 3, "oat": (50.0, 26.0),
     "tariff": {"id": "demo-office", "name": "Office (Chicago)", "currency": "USD", "energy_rate": 0.09, "gas_rate": 0.035,
                "tou": [{"days": "weekdays", "from": "10:00", "to": "20:00", "rate": 0.15}],
                "demand_rate": 12.0, "fixed_monthly": 60.0, "demand_interval_min": 30}},
    {"bid": "d3", "dis": "Demo School", "tz": "Toronto", "iana": "America/Toronto", "city": "Toronto", "country": "CA",
     "area": _q(5500, "m²"), "kind": "school", "units": 2, "oat": (47.0, 25.0),
     "tariff": {"id": "demo-school", "name": "School (Toronto)", "currency": "CAD", "energy_rate": 0.13, "gas_rate": 0.045,
                "demand_rate": 14.0, "fixed_monthly": 90.0}},
]

# (rule, equip, point or None, window start, end (the site's local dates), what was planted)
PLANTED = [
    ("rtu_fan_24h", "d2.rtu2", None, "2026-10-05", "2026-10-19",
     "RTU-2's fan left in hand: running around the clock for two weeks"),
    ("rtu_heat_cool", "d2.rtu3", None, "2026-03-09", "2026-03-21",
     "RTU-3's heating stage stuck on: cooling fights it whenever the fan runs"),
    ("sensor_flat", "d2.rtu1", "d2.rtu1.zat", "2026-11-09", "2026-11-23", "RTU-1's zone sensor frozen at 70.4°F"),
    ("ahu_heat_cool", "d3.ahu1", None, "2026-05-11", "2026-05-29",
     "AHU-1's heating valve stuck at 35% in late spring: the cooling valve opens to hold discharge air"),
    ("ahu_fan_24h", "d3.ahu2", None, "2026-02-02", "2026-02-14", "AHU-2 left running through the nights for twelve days"),
]
CONSEQUENCES = {"rtu_heat_cool": ["rtu_dat_sp"]}
# not faults: what a rule rightly reports about how the buildings are used. (rule, equip, start, end, what)
EVENTS = [("meter_demand_spike", "d3.mtr1", "2026-09-08", "2026-09-12",
           "the first school days after the summer set a new monthly peak, as they do every September")]
# the school's breaks, local dates [start, end)
CLOSED = [("2026-01-01", "2026-01-05"), ("2026-03-16", "2026-03-23"), ("2026-06-26", "2026-09-08"),
          ("2026-12-19", "2027-01-04")]


def _site(bid: str) -> dict:
    return next(s for s in SITES if s["bid"] == bid)


def _between(t, zone, a, b):
    return (t >= pd.Timestamp(a, tz=zone).timestamp()) & (t < pd.Timestamp(b, tz=zone).timestamp())


def records() -> list[dict]:
    out: list[dict] = []
    for s in SITES:
        sid = s["bid"]
        out.append({"id": _ref(sid), "bid": sid, "dis": s["dis"], "site": M, "tz": s["tz"], "area": s["area"],
                    "geoCity": s["city"], "geoCountry": s["country"], "weatherSimulated": M, s["kind"]: M})
        equips = []
        kind, spec, markers = (("rtu", RTU, "rtu") if s["kind"] == "office" else ("ahu", AHU, "ahu airHandlingEquip"))
        for i in range(1, s["units"] + 1):
            equips.append((f"{sid}.{kind}{i}", f"{kind.upper()}-{i}", markers, spec,
                           {"coolingCapacity": _q(25 if kind == "rtu" else 40, "tonref"),
                            "heatingCapacity": _q(300 if kind == "rtu" else 400, "kBtu/h"),
                            "designAirFlow": _q(10000 if kind == "rtu" else 14000, "cfm")}))
        equips.append((f"{sid}.mtr1", "MTR-1", "meter elec siteMeter", METER, {}))
        for bid, dis, mk, pts, extra in equips:
            out.append({"id": _ref(bid), "bid": bid, "dis": dis, "equip": M, "siteRef": _ref(sid),
                        **{m: M for m in mk.split()}, **extra})
            for suffix, pdis, pkind, unit, pm in pts:
                rec = {"id": _ref(f"{bid}.{suffix}"), "bid": f"{bid}.{suffix}", "dis": f"{dis} {pdis}", "point": M,
                       "his": M, "kind": pkind, "tz": s["tz"], "equipRef": _ref(bid), "siteRef": _ref(sid),
                       **{m: M for m in pm.split()}}
                if unit:
                    rec["unit"] = unit
                out.append(rec)
    return out


def simulate(bid: str, start: datetime | None = None, end: datetime | None = None, seed: int = SEED) -> tuple:
    """(epoch seconds, {point bid: values}, outside air) for one of these sites, at 15 minutes."""
    s = _site(bid)
    zone = s["iana"]
    start = start or datetime(YEAR, 1, 1, tzinfo=timezone.utc)
    end = end or min(datetime(YEAR + 1, 1, 1, tzinfo=timezone.utc), datetime.now(timezone.utc))
    idx = pd.date_range(pd.Timestamp(start).tz_convert("UTC").ceil(f"{STEP_MIN}min"), pd.Timestamp(end).tz_convert("UTC"),
                        freq=f"{STEP_MIN}min", inclusive="left")
    t = ((idx - pd.Timestamp(0, tz="UTC")) // pd.Timedelta(seconds=1)).to_numpy(np.int64)
    loc = idx.tz_convert(zone)
    n = len(t)
    rng = np.random.default_rng(seed + (2 if bid == "d3" else 0))
    hour = loc.hour.values + loc.minute.values / 60
    weekday = loc.day_of_week.values < 5
    season = -np.cos(2 * np.pi * (loc.day_of_year.values - 20) / 365.0)
    mean, amp = s["oat"]
    oat = mean + amp * season + 8 * np.sin(2 * np.pi * (hour - 9) / 24) + _walk(rng, n, 0.6, 0.995)

    def noise(x):
        return rng.normal(0, x, n)

    def window(a, b):
        return _between(t, zone, a, b)

    v: dict[str, np.ndarray] = {}
    if s["kind"] == "office":
        occ = weekday & (hour >= 7) & (hour < 18)
        fan = weekday & (hour >= 6) & (hour < 18)
        units_kw = np.zeros(n)
        for i in range(1, s["units"] + 1):
            b = f"{bid}.rtu{i}"
            on = fan | window(*PLANTED[0][3:5]) if b == "d2.rtu2" else fan.copy()
            stuck = window(*PLANTED[1][3:5]) if b == "d2.rtu3" else np.zeros(n, bool)
            cool = on & ((oat > 58) | stuck)
            heat = on & ((oat < 50) | stuck)
            datsp = np.where(cool, 55.0, np.where(heat, 95.0, 62.0))
            # unoccupied the zone floats between setbacks of 66 °F (heating) and 79 °F (cooling)
            ztarget = np.where(on, 72.0, np.clip(72 + (oat - 60) * 0.25, 66, 79))
            zat = _lag(ztarget[:, None], 45)[:, 0] + noise(0.15)
            dat = np.where(on, datsp + noise(0.4), zat - 1 + noise(0.3))
            dat = np.where(stuck & on, 75 + noise(1.0), dat)  # heat and cooling cancel: lukewarm discharge
            v[f"{b}.dat"], v[f"{b}.datsp"] = dat, datsp
            v[f"{b}.sfs"], v[f"{b}.heat"], v[f"{b}.cool"] = on, heat, cool
            v[f"{b}.zatsp"] = np.full(n, 72.0)
            v[f"{b}.occ"] = occ.copy()
            v[f"{b}.zat"] = np.where(window(*PLANTED[2][3:5]), 70.4, zat) if b == "d2.rtu1" else zat
            units_kw += on * 3.0 + cool * (8 + 0.6 * np.clip(oat - 58, 0, None))
        kw = 55 + 75 * occ + units_kw + noise(2)
    else:
        day = loc.normalize().tz_localize(None)
        closed = np.zeros(n, bool)
        for a, b in CLOSED:
            closed |= (day >= pd.Timestamp(a)) & (day < pd.Timestamp(b))
        occ = weekday & ~closed & (hour >= 7.5) & (hour < 16)
        fan = weekday & ~closed & (hour >= 6.5) & (hour < 16)
        units_kw = np.zeros(n)
        for i in range(1, s["units"] + 1):
            b = f"{bid}.ahu{i}"
            on_b = fan | window(*PLANTED[4][3:5]) if b == "d3.ahu2" else fan.copy()
            rat_true = np.where(on_b, 72 + 0.8 * season, 68 + 4 * season) + _walk(rng, n, 0.05, 0.98)
            datsp = np.clip(65 - (oat - 40) * 0.5, 55, 65)
            stuck = window(*PLANTED[3][3:5]) if b == "d3.ahu1" else np.zeros(n, bool)
            extra = np.where(stuck, 35 / 100 * 15, 0.0)
            target = datsp - 2 - extra
            econ = oat < rat_true - 1
            oaf = np.where(econ, np.clip((rat_true - target) / np.maximum(rat_true - oat, 0.1), 0.2, 1.0), 0.2)
            mat_true = oaf * oat + (1 - oaf) * rat_true
            need = mat_true + 2 - datsp + extra
            ccv = np.where(need > 0.3, np.clip(need / 26 * 100, 0, 100), 0.0)
            hcv = np.where(need < -0.3, np.clip(-need / 15 * 100, 0, 100), 0.0)
            hcv = np.where(stuck, 35.0, hcv)
            on = on_b.astype(float)
            freeze = (1 - on) * np.clip((38 - oat) / 18 * 60, 0, 60)  # coil freeze protection with the fan off
            v[f"{b}.dat"] = np.where(on_b, datsp + np.maximum(need - 26, 0) + noise(0.35), rat_true - 3 + noise(0.3))
            v[f"{b}.datsp"] = datsp
            v[f"{b}.rat"] = rat_true + noise(0.15)
            v[f"{b}.mat"] = np.where(on_b, mat_true, rat_true - 1) + noise(0.3)
            v[f"{b}.oat"] = oat + noise(0.3)
            v[f"{b}.dap"] = on * 1.5 + noise(0.04)
            v[f"{b}.dapsp"] = np.full(n, 1.5)
            v[f"{b}.sfs"], v[f"{b}.sfc"] = on_b.copy(), on_b.copy()
            load = np.clip(np.abs(need) / 20, 0, 1)
            v[f"{b}.sfspd"] = on * (40 + 45 * load) + noise(0.8) * on
            v[f"{b}.ccv"] = on * ccv
            v[f"{b}.hcv"] = on * hcv + freeze
            v[f"{b}.oad"] = on * oaf * 100
            v[f"{b}.rah"] = 40 + 9 * season + noise(1.5)
            days = (t - t[0]) / 86400
            v[f"{b}.filt"] = 0.45 + 0.35 * ((days + 31 * i) % 90) / 90 + 0.1 * on + noise(0.01)
            units_kw += on * (10 + 18 * load) + on * ccv / 100 * 45
        # in the breaks the office and the custodians are in on weekdays: a day load, so a closed week's
        # nights aren't "high" against its own peak
        staff = weekday & closed & (hour >= 8) & (hour < 16)
        kw = 35 + 140 * occ + 60 * staff + units_kw + noise(2)
    m = f"{bid}.mtr1"
    v[f"{m}.kw"] = kw
    v[f"{m}.kwh"] = np.round(np.cumsum(kw * STEP_MIN / 60), 2)
    v[f"{m}.v"] = 480 + noise(1.5)
    v[f"{m}.pf"] = 0.94 + noise(0.006)
    for k, x in v.items():
        if x.dtype != bool:
            v[k] = np.round(x.astype(float), 3)
    return t, v, np.round(oat, 2)


def _write(app, t, values: dict) -> int:
    from baler.single import history

    recs = {r["bid"]: r for r in records() if r.get("point")}
    n = 0
    with app.pool.connection() as conn, history.writer("engine", "demo"):  # data the demo makes up
        for bid, x in values.items():
            ok = ~np.isnan(x) if x.dtype != bool else np.ones(len(x), bool)
            vals = x[ok].tolist() if x.dtype == bool else x[ok].astype(float).tolist()
            rows = list(zip([f"urn:point:haystack/demo/{bid}"] * len(vals), vals, (t[ok] * 1000).tolist(),
                            [recs[bid].get("unit")] * len(vals)))
            history.write_point_values(conn, rows)
            n += len(rows)
    return n


def _weather(app, bid: str, t, oat, replace: bool) -> int:
    """The site's weather station carries its simulated outside air (see demo.weather)."""
    import json

    from baler import haystack_api as ha
    from baler.single import history
    from baler.single import weather as wx

    s = _site(bid)
    recs = app.backend.read_filter(f"site and dis=={json.dumps(s['dis'])}", 1)
    if not recs:
        return 0
    site = ha.ref_to_uri("@" + recs[0]["id"].id)
    temp, _ = wx._ensure_station(app, site, s["dis"])
    with app.pool.connection() as conn, history.writer("engine", "demo"):  # data the demo makes up
        if replace:
            history.delete_point_history(conn, temp)
            conn.execute("DELETE FROM weather_sites WHERE site_uri = ?", (site,))
        rows = list(zip([temp] * len(t), oat.astype(float).tolist(), (t * 1000).tolist(), ["°F"] * len(t)))
        history.write_point_values(conn, rows)
    return len(rows)


def tariffs(app) -> None:
    """Each site's own tariff, assigned to it (kept if an admin has since changed it)."""
    from baler.single import energy

    have = {t["id"] for t in energy.tariffs(app)}
    for s in SITES:
        if s["tariff"]["id"] not in have:
            energy.save_tariff(app, dict(s["tariff"]))
        recs = app.backend.read_filter(f'site and dis=="{s["dis"]}"', 1)
        if recs:
            with app.pool.connection() as conn:
                got = conn.execute("SELECT tariff_id FROM site_tariffs WHERE site_ref = ?", (recs[0]["id"].id,)).fetchone()
            if not got:
                energy.assign(app, recs[0]["id"].id, s["tariff"]["id"])


def calendar(app) -> int:
    """The school's breaks (CLOSED) in its site calendar, unless it has entries already (an admin's own
    stay as they are). Returns entries added."""
    import datetime as dt

    from baler.single import site_calendar

    recs = app.backend.read_filter('site and dis=="Demo School"', 1)
    if not recs or site_calendar.entries(app, recs[0]["id"].id):
        return 0
    sid = recs[0]["id"].id
    names = {"01-01": "winter break", "03-16": "March break", "06-26": "summer", "12-19": "winter break"}
    return len(site_calendar.add(app, [
        {"site": sid, "from": a, "to": (dt.date.fromisoformat(b) - dt.timedelta(days=1)).isoformat(), "kind": "closed",
         "label": names.get(a[5:], "break")} for a, b in CLOSED], "demo"))


def build(app, start: datetime | None = None, end: datetime | None = None) -> dict:
    """Import the two sites and write their history and weather; their tariffs. Run into an existing demo
    (`python -m baler.single demo --sites-only`) it adds them beside the hospital, which it doesn't touch."""
    import json

    import openhay as oh

    from baler.haystack_import import import_records

    import_records(app.store, [oh.from_hayson(r) for r in json.loads(json.dumps(records()))], "demo")
    n = 0
    for s in SITES:
        t, v, oat = simulate(s["bid"], start, end)
        n += _write(app, t, v) + _weather(app, s["bid"], t, oat, replace=True)
    tariffs(app)
    calendar(app)
    return {"samples": n, "planted": planted()}


def planted() -> list[dict]:
    return [{"rule": r, "equip": e, "point": p, "start": a, "end": b, "what": w, "site": e.split(".")[0],
             "tz": _site(e.split(".")[0])["iana"], "also": CONSEQUENCES.get(r, [])} for r, e, p, a, b, w in PLANTED]


def events() -> list[dict]:
    return [{"rule": r, "equip": e, "start": a, "end": b, "what": w, "tz": _site(e.split(".")[0])["iana"]}
            for r, e, a, b, w in EVENTS]


def feed(app, now: datetime | None = None) -> int:
    """Bring each site's history up to now, as demo.feed does for the hospital: a day of lead-in, the seed
    following the window, and the register carried on from its last stored reading."""
    from baler.single import history

    now = now or datetime.now(timezone.utc)
    n = 0
    for s in SITES:
        bid = s["bid"]
        with app.pool.connection() as conn:
            last = conn.execute("SELECT MAX(last_ts) FROM points WHERE uri LIKE ?",
                                (f"urn:point:haystack/demo/{bid}.%",)).fetchone()[0]
        if last is None or now.timestamp() - last / 1000 < STEP_MIN * 60:
            continue
        t, v, oat = simulate(bid, datetime.fromtimestamp(last / 1000 - 86400, timezone.utc), now,
                             seed=SEED + int(last // 1000 // (STEP_MIN * 60)))
        keep = t > last // 1000
        if not keep.any():
            continue
        out = {k: x[keep] for k, x in v.items()}
        reg = f"{bid}.mtr1.kwh"
        with app.pool.connection() as conn:
            ts, vals = history.read_arrays(conn, f"urn:point:haystack/demo/{reg}", int(last) - 86_400_000)
        ok = ~np.isnan(vals) if len(vals) else np.array([], bool)
        if ok.any():
            before, at = float(vals[ok][-1]), int(ts[ok][-1]) // 1000
            hours = np.diff(np.concatenate([[at], t[keep]])) / 3600
            out[reg] = np.round(before + np.cumsum(out[f"{bid}.mtr1.kw"] * hours), 2)
        n += _write(app, t[keep], out) + _weather(app, bid, t[keep], oat[keep], replace=False)
    return n


def present(app) -> bool:
    return bool(app.backend.read_filter(f'site and dis=="{SITES[0]["dis"]}"', 1))

