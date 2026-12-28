"""Energy on single-node (baler.single.energy): meters found by tags (a
register or power, never a chiller's own kW), a tariff with time-of-use,
demand and fixed charges, kWh per area, degree days from the site's
weather, a weather-normalised baseline with savings, and a portfolio total."""

from __future__ import annotations

import json
import math
import threading
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

import pytest

oh = pytest.importorskip("openhay")
pytest.importorskip("pyoxigraph")
pd = pytest.importorskip("pandas")
requests = pytest.importorskip("requests")

import synthetic_dataset as dataset

UTC = timezone.utc
NY = ZoneInfo("America/New_York")
U = "urn:point:haystack/site/"
# a 28-day window ending at last midnight (New York): baseline = first 14 days, report = last 14
END = datetime.now(NY).replace(hour=0, minute=0, second=0, microsecond=0)
START = END - timedelta(days=28)
MID = START + timedelta(days=14)


def _temp(day: int) -> float:  # °F, cold and mild spells by turns, all below 65: both periods see the same weather
    return 45.0 + 15.0 * math.sin(day * 0.9)


def _s1_kwh_per_hour(day: int, report: bool) -> float:
    # baseline: 20 kWh/h + 2 kWh/h per HDD (65 °F base); the report period uses 10 % less
    hdd = max(65.0 - _temp(day), 0)
    return (20.0 + 2.0 * hdd) * (0.9 if report else 1.0)


@pytest.fixture(scope="module")
def live(tmp_path_factory):
    from baler import haystack_api as ha
    from baler.haystack_import import import_records
    from baler.single import history as hist
    from baler.single import weather
    from baler.single.app import App, make_server

    app = App(tmp_path_factory.mktemp("energy"), graph_in_memory=True)
    import_records(app.store, [oh.from_hayson(r) for r in json.loads(json.dumps(dataset.records(dataset.SMALL)))],
                   "site")
    app.accounts.create_user("admin@example.com", "correct-horse-9", "admin")
    app.accounts.create_user("viewer@example.com", "correct-horse-9", "viewer")
    s1 = app.backend.read_filter('site and dis=="Riverside Hospital"', 1)[0]["id"].id
    temp_uri, _ = weather._ensure_station(app, ha.ref_to_uri(s1), "Riverside Hospital")
    rows, reg = [], 1000.0
    t = START - timedelta(hours=2)
    while t < END + timedelta(hours=1):
        day = (t - START).days
        per_h = _s1_kwh_per_hour(day, t >= MID)
        # a register reading is the total through its time: the one at t closes the 15 minutes before t
        was = t - timedelta(minutes=15)
        reg += _s1_kwh_per_hour((was - START).days, was >= MID) / 4
        tt = t.astimezone(UTC)
        rows += [(U + "s1.mtr1.kwh", round(reg, 4), tt, "kWh"), (U + "s1.mtr1.kw", per_h, tt, "kW"),
                 (U + "s1.ch1.kw", 500.0, tt, "kW"),    # a chiller's own power: not a meter
                 (U + "s2.mtr1.kw", 10.0, tt, "kW"),    # site 2: power only, no register
                 (temp_uri, _temp(day), tt, "°F")]
        t += timedelta(minutes=15)
    with app.pool.connection() as conn:
        hist.write_point_values(conn, rows)
    srv = make_server(app, "127.0.0.1", 0)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    base = f"http://127.0.0.1:{srv.server_address[1]}"

    def hdr(email="admin@example.com"):
        tok = requests.post(base + "/auth/login", json={"email": email, "password": "correct-horse-9"}).json()["token"]
        return {"Authorization": f"Bearer {tok}"}
    yield app, base, hdr, s1
    srv.shutdown()
    app.close()


def _rng(a, b):
    return f"{a.date()}..{(b - timedelta(days=1)).date()}"


def _pin_now(monkeypatch, at):
    """The clock the Energy view and range resolution read, pinned to `at` (an aware datetime)."""
    from baler.single import energy, ranges

    class _At(datetime):
        @classmethod
        def now(cls, tz=None):
            return at if tz is None else at.astimezone(tz)

    monkeypatch.setattr(ranges, "datetime", _At)
    monkeypatch.setattr(energy, "_now", lambda: at.timestamp())
    energy._MEMO.clear()


TARIFF = {"name": "Commercial TOU", "currency": "USD", "energy_rate": 0.10, "demand_rate": 10.0,
          "fixed_monthly": 30.4375, "tou": [{"days": "weekdays", "from": "14:00", "to": "19:00", "rate": 0.30}],
          "default": True}


def test_kwh_cost_and_normalisation_per_site_and_portfolio(live):
    _, base, hdr, s1 = live
    t = requests.post(base + "/energy/tariffs", headers=hdr(), json=TARIFF)
    assert t.status_code == 200, t.text
    assert requests.post(base + "/energy/tariffs", headers=hdr("viewer@example.com"), json=TARIFF).status_code == 403
    e = requests.get(base + "/energy", headers=hdr("viewer@example.com"), params={"range": _rng(MID, END)}).json()
    rows = {r["dis"]: r for r in e["sites"]}
    r1, r2 = rows["Riverside Hospital"], rows["Northgate Clinic"]
    hours = pd.date_range(MID, END, freq="1h", inclusive="left")
    want = sum(_s1_kwh_per_hour((h - START).days, True) for h in hours)
    assert r1["meter_points"] == 1 and r1["kwh"] == pytest.approx(want, rel=1e-3)  # the register only
    assert r2["meter_points"] == 1 and r2["kwh"] == pytest.approx(10.0 * len(hours), rel=1e-3)  # chiller not counted
    rate = [0.30 if h.day_of_week < 5 and 14 <= h.hour < 19 else 0.10 for h in hours]
    energy_cost = sum(_s1_kwh_per_hour((h - START).days, True) * r for h, r in zip(hours, rate))
    assert r1["cost_energy"] == pytest.approx(energy_cost, rel=1e-3)
    peaks: dict = {}  # each calendar month's (site time) peak hour
    for h in hours:
        k = h.strftime("%Y-%m")
        peaks[k] = max(peaks.get(k, 0.0), _s1_kwh_per_hour((h - START).days, True))
    # 14 days are part of a month (or two): demand and fixed are billed monthly, so they are listed to
    # date and kept out of the cost (QA B2); each month's peak is on the tariff's 15-minute interval
    assert r1["cost_demand"] is None and r1["cost_fixed"] is None
    assert r1["cost"] == pytest.approx(r1["cost_energy"], abs=0.01)
    assert {b["month"]: b["peak_kw"] for b in r1["billing"]} == pytest.approx(peaks, rel=1e-3)
    assert all(not b["whole"] and b["fixed_charge"] == 30.44 for b in r1["billing"])
    assert [b["demand_charge"] for b in r1["billing"]] == pytest.approx([10.0 * v for v in peaks.values()], rel=1e-3)
    assert r1["cost_note"].startswith("demand and fixed charges are billed by calendar month")
    assert r1["currency"] == "USD" and r1["tariff"] == "Commercial TOU"
    assert r1["area"] == 120000.0 and r1["kwh_per_area"] == pytest.approx(r1["kwh"] / 120000.0, rel=1e-3)
    # #558: the same figure in either unit; a site with no area (or one without a unit) has none
    assert r1["kwh_per_ft2"] == pytest.approx(r1["kwh"] / 120000.0, rel=1e-3)
    assert r1["kwh_per_m2"] == pytest.approx(r1["kwh"] / (120000.0 * 0.09290304), rel=1e-3)
    assert e["totals"]["kwh_per_m2"] == pytest.approx(
        (r1["kwh"] + r2["kwh"]) / ((r1["area"] + r2["area"]) * 0.09290304), rel=1e-3)
    from baler.single import energy

    assert energy._area_in({"area": None, "area_unit": None, "kwh": 5.0}, "m²") is None
    assert energy._area_in({"area": 10.0, "area_unit": None, "kwh": 5.0}, "m²") is None
    assert energy._area_in({"area": 10.0, "area_unit": "kW", "kwh": 5.0}, "m²") is None
    assert r1["dd_base"] == 65.0 and r1["hdd"] == pytest.approx(sum(max(65 - _temp(d), 0) for d in range(14, 28)), abs=0.5)
    assert r2["hdd"] is None  # no weather there
    assert e["totals"]["kwh"] == pytest.approx(r1["kwh"] + r2["kwh"], abs=0.2)
    assert e["totals"]["cost"] == pytest.approx(r1["cost"] + r2["cost"], abs=0.02)
    assert e["totals"]["cost_note"].startswith("Riverside Hospital: demand and fixed")
    only = requests.get(base + "/energy", headers=hdr(), params={"range": _rng(MID, END), "sites": s1}).json()
    assert [r["dis"] for r in only["sites"]] == ["Riverside Hospital"]


def test_a_site_tariff_overrides_the_default_and_bad_tariffs_are_refused(live):
    _, base, hdr, s1 = live
    flat = requests.post(base + "/energy/tariffs", headers=hdr(), json={"name": "Flat", "energy_rate": 0.2}).json()
    assert requests.post(base + "/energy/sites", headers=hdr(), json={"site": s1, "tariff_id": flat["id"]}).ok
    e = requests.get(base + "/energy", headers=hdr(), params={"range": _rng(MID, END), "sites": s1}).json()
    r = e["sites"][0]
    assert r["tariff"] == "Flat" and r["cost_energy"] == pytest.approx(r["kwh"] * 0.2, rel=1e-3) and r["cost_demand"] == 0
    assert requests.post(base + "/energy/sites", headers=hdr(), json={"site": s1, "tariff_id": None}).ok
    for bad in ({"name": ""}, {"name": "x", "energy_rate": -1}, {"name": "x", "currency": "dollars"},
                {"name": "x", "tou": [{"from": "25:00", "to": "26:00", "rate": 1}]}):
        assert requests.post(base + "/energy/tariffs", headers=hdr(), json=bad).status_code == 400, bad
    assert requests.post(base + "/energy/sites", headers=hdr(), json={"site": s1, "tariff_id": "nope"}).status_code == 400


def test_a_weather_normalised_baseline_finds_the_savings(live):
    _, base, hdr, s1 = live
    b = requests.get(base + "/energy/baseline", headers=hdr(), params={
        "site": s1, "baseline": _rng(START, MID), "range": _rng(MID, END)}).json()
    m = b["model"]
    assert b["tz"] == "America/New_York"  # its chart's days (#473)
    assert m["terms"] == ["intercept", "per HDD"] and m["days"] == 14 and m["r2"] > 0.99, b
    assert m["reliable"] and all(c["ok"] for c in m["checks"]) and len(m["candidates"]) >= 3
    assert m["coefficients"]["per HDD"] == pytest.approx(48.0, rel=0.02)  # 2 kWh/h per HDD = 48 kWh/day
    rep = b["report"]
    assert rep["days"] == 14 and rep["savings_pct"] == pytest.approx(10.0, abs=0.3)
    assert rep["finding"] and rep["verdict"].startswith("Saved ") and 0 <= rep["uncertainty_kwh"] < rep["savings_kwh"]
    assert rep["calendar"].startswith("Site calendar not used: ")
    day = (START + timedelta(days=2)).date().isoformat()
    e = requests.post(base + "/calendar", headers=hdr(), json={"site": s1, "from": day, "kind": "holiday"}).json()["added"][0]
    used = requests.get(base + "/energy/baseline", headers=hdr(), params={
        "site": s1, "baseline": _rng(START, MID), "range": _rng(MID, END)}).json()["report"]["calendar"]
    requests.delete(base + f"/calendar/{e['id']}", headers=hdr())
    assert used == "Site calendar used: it has 1 holiday in the baseline and this period."
    assert rep["overlap"] is None and b["model"]["degree_day_unit"] == "°F·day"
    lapped = requests.get(base + "/energy/baseline", headers=hdr(), params={
        "site": s1, "baseline": _rng(START, MID + timedelta(days=3)), "range": _rng(MID, END)}).json()["report"]["overlap"]
    assert lapped.startswith("The baseline and this period share 3 days (") and MID.date().isoformat() in lapped  # #497
    # the day after the data has an hour of readings: in both periods, compared in neither, so not counted
    late = _rng(MID, END + timedelta(days=1))
    lapped = requests.get(base + "/energy/baseline", headers=hdr(), params={
        "site": s1, "baseline": _rng(START, END + timedelta(days=1)), "range": late}).json()["report"]
    assert lapped["partial_days_left_out"] == [END.date().isoformat()], lapped["partial_days_left_out"]
    assert lapped["overlap"].startswith("The baseline and this period share 14 days ("), lapped["overlap"]
    # ten baseline days are too few to judge a model on: said so, and no saving claimed
    short = requests.get(base + "/energy/baseline", headers=hdr(), params={
        "site": s1, "baseline": _rng(START, START + timedelta(days=10)), "range": _rng(MID, END)}).json()
    assert not short["model"]["reliable"] and not short["report"]["finding"]
    assert short["report"]["verdict"].startswith("Not reliable enough to report savings: baseline days 10")
    assert rep["expected_kwh"] - rep["actual_kwh"] == pytest.approx(rep["savings_kwh"], abs=0.2)
    bad = requests.get(base + "/energy/baseline", headers=hdr(), params={"site": s1, "baseline": "1999-01-01",
                                                                       "range": _rng(MID, END)})
    assert bad.status_code == 400


def test_a_site_sets_its_own_baseline_limits_with_a_source_and_a_reason(live):
    """#548: the limits say which documents they are from; an admin records the site's own; a sentence says the result."""
    from baler.single import edit, energy

    app, base, hdr, s1 = live
    s2 = app.backend.read_filter('site and dis=="Northgate Clinic"', 1)[0]["id"].id

    def got(who="admin@example.com"):
        return requests.get(base + "/energy/baseline", headers=hdr(who), params={
            "site": s1, "baseline": _rng(START, MID), "range": _rng(MID, END)}).json()

    def post(body, who="admin@example.com"):
        return requests.post(base + "/energy/limits", headers=hdr(who), json=body)

    b = got()
    assert (b["limits"]["cv_rmse_pct"], b["limits"]["nmbe_pct"], b["limits"]["own"]) == (25.0, 0.5, False)
    for words in ("ASHRAE Guideline 14 as LBNL's M&V 2.0", "not confirmed", "14-2014, Annex B"):
        assert words in b["limits"]["says"]
    assert b["report"]["plain"] == ("The building used about 10 % less energy than the baseline says it would have, a gap "
                                    "larger than this method's margin of error.")
    own = {"site": s1, "cv_rmse_pct": 3, "nmbe_pct": 5, "source": "Programme guide, 3rd ed., 4.2", "reason": "utility rebate"}
    assert post(own, "viewer@example.com").status_code == 403
    for bad in ({"source": ""}, {"reason": " "}, {"cv_rmse_pct": 0}, {"cv_rmse_pct": True}, {"cv_rmse_pct": 1e-300},
                {"nmbe_pct": 0.009}, {"nmbe_pct": None}, {"nmbe_pct": 21}, {"site": "nope"}, {"source": "x" * 201}):
        assert post({**own, **bad}).status_code == 400, bad
    assert energy.limits_for(app, s1)["own"] is False  # nothing refused was kept
    try:
        assert post(own).json()["set_by"] == "admin@example.com"
        b = got("viewer@example.com")
        assert "set_by" not in b["limits"]
        assert "from Programme guide, 3rd ed., 4.2. Reason: utility rebate. Baler's defaults are" in b["limits"]["says"]
        checks = {c["check"]: c for c in b["model"]["checks"]}
        assert [checks[k]["limit"] for k in ("CV(RMSE) %", "held-out CV(RMSE) %", "NMBE %")] == ["< 3", "< 3", "within ±5"]
        assert energy.limits_for(app, s2)["own"] is False  # one site's only
        assert post({"site": s1, "cv_rmse_pct": None, "nmbe_pct": None, "reason": "rebate over"}).json()["own"] is False
        with app.pool.connection() as conn:  # every change kept, with who
            rows = conn.execute("SELECT reason, set_by FROM baseline_limits ORDER BY id").fetchall()
        assert [tuple(r) for r in rows] == [("utility rebate", "admin@example.com"), ("rebate over", "admin@example.com")]
    finally:
        assert edit.forget(app, ["urn:equip:haystack:" + "nothing"])["baseline_limits"] == 0
        from baler import haystack_api as ha

        assert edit.forget(app, [ha.ref_to_uri("@" + s1)])["baseline_limits"] >= 1  # a site made again starts afresh


def test_a_meter_tagged_with_another_zone_is_read_on_its_sites_clock(live):
    """#614: a New York site whose meter points are tagged UTC has the same days, time-of-use cost, billing and baseline
    as with its own zone's tag, and the answer says once that the two differ."""
    from baler.single import energy

    app, base, hdr, s1 = live
    h = hdr()
    pts = [p["id"].id for p in app.backend.read_filter("point and elec and (energy or power)", None)
           if p["id"].id.endswith(("s1.mtr1.kwh", "s1.mtr1.kw"))]
    assert len(pts) == 2

    def tag(tz):
        for p in pts:
            r = requests.patch(base + "/records", headers=h, json={"id": "@" + p, "set": {"tz": tz}})
            assert r.ok, r.text

    def figures():
        e = energy.summary(app, _rng(MID, END), [s1])
        return e["totals"].pop("zone_note"), e["sites"], e["totals"], energy.baseline(
            app, s1, START.timestamp(), MID.timestamp(), MID.timestamp(), END.timestamp())

    mine = energy.save_tariff(app, {**TARIFF, "name": "Evening TOU", "default": False})["id"]
    energy.assign(app, s1, mine)
    try:
        own_note, *own = figures()
        tag("UTC")
        note, *other = figures()
        tag("Detroit")  # another name for a clock that has read the same since 2000
        assert energy.summary(app, _rng(MID, END), [s1])["totals"]["zone_note"] is None
    finally:
        tag("New_York")
        energy.assign(app, s1, None)
        with app.pool.connection() as conn:
            conn.execute("DELETE FROM tariffs WHERE id = ?", (mine,))
    row = other[0][0]
    assert row["tz"] == "America/New_York" and len(row["daily"]) == 14 and row["partial_days"] == {}
    hours = pd.date_range(MID, END, freq="1h", inclusive="left")  # worked by hand, on New York's clock
    assert row["cost_energy"] == pytest.approx(sum(
        _s1_kwh_per_hour((x - START).days, True) * (0.30 if x.day_of_week < 5 and 14 <= x.hour < 19 else 0.10) for x in hours), rel=1e-3)
    assert other == own
    assert own_note is None
    assert note == ("days, months and time-of-use hours are on each site's own clock, not the time zone its meter points are "
                    "tagged with: Riverside Hospital is on America/New_York time, its meter points are tagged UTC")


def test_an_energy_tile_on_a_dashboard(live):
    _, base, hdr, _ = live
    did = requests.post(base + "/dashboards", headers=hdr(), json={
        "name": "Energy", "range": _rng(MID, END), "tiles": [{"type": "energy", "title": "Energy and cost"}]}).json()["id"]
    d = requests.get(base + f"/dashboards/{did}/data", headers=hdr()).json()["tiles"][0]["data"]
    assert d["kind"] == "energy" and len(d["sites"]) == 2 and d["totals"]["kwh"] > 0, d
    assert "kWh" in requests.get(base + f"/dashboards/{did}/report", headers=hdr()).text


def test_every_role_sees_the_tariffs_read_only_and_a_deployment_can_hide_the_rates(live, monkeypatch):
    """Acceptance run 3 (energy manager, operator account): the tariffs were on an admin-only panel, so a bill
    couldn't be checked against them. Every role reads them (only an admin changes them); a deployment that keeps
    rates from tenants sets BALER_HIDE_TARIFF_RATES and non-admins see which tariff prices a site, not its rates."""
    _, base, hdr, _ = live
    t = requests.post(base + "/energy/tariffs", headers=hdr(), json={**TARIFF, "name": "Seen", "default": False}).json()
    seen = lambda who: next(x for x in requests.get(base + "/energy/tariffs", headers=hdr(who)).json()
                            if x["id"] == t["id"])
    assert seen("viewer@example.com")["energy_rate"] == 0.10 and "rates_hidden" not in seen("viewer@example.com")
    assert requests.delete(base + f"/energy/tariffs/{t['id']}", headers=hdr("viewer@example.com")).status_code == 403
    monkeypatch.setenv("BALER_HIDE_TARIFF_RATES", "1")
    v = seen("viewer@example.com")
    assert v["rates_hidden"] is True and v["name"] == "Seen" and v["currency"] == "USD", v
    assert not {"energy_rate", "tou", "demand_rate", "fixed_monthly"} & set(v), v
    assert seen("admin@example.com")["energy_rate"] == 0.10
    requests.delete(base + f"/energy/tariffs/{t['id']}", headers=hdr())


def test_a_meters_kpi_and_the_energy_view_agree_with_its_known_use_over_whole_days(live, monkeypatch):
    """Orchestrator (energy register question): the live demo must never show two energy figures for one meter. S1's
    register is seeded with a known use per hour; over whole days the library's meter KPI (the register's rise per
    local day) and the Energy view both equal it. Over a range that runs to now, the Energy view counts today so far
    and says the range is in progress; the KPI leaves the day out and says so."""
    from baler.single import calc_engine, calc_library, energy, kpis

    app, _, _, _s1 = live
    calc_library.install(app, "meter_kwh", "admin@example.com")
    now = datetime.now(UTC)
    for _ in range(6):
        calc_engine.tick(app, int(now.timestamp() * 1000))
    a, b = START + timedelta(days=1), END  # whole New York days with readings either side
    known = sum(_s1_kwh_per_hour(d, START + timedelta(days=d) >= MID) * 24 for d in range(1, 28))
    rng = _rng(a, b)
    site = next(m["site"] for m in kpis.members(app, "Meter kWh a day"))
    k = next(x for x in kpis.kpi(app, "Meter kWh a day", rng)["sites"] if x["site"] == site)
    e = next(x for x in energy.summary(app, rng, None)["sites"] if x["site"] == site)
    assert k["days_counted"] == 27 and k["excluded_days"] == 0, k
    # the calc keeps each day to 0.1 kWh (its precision): 27 days are within 27 x 0.05 of the exact use. Before, each
    # day's last 15 minutes were counted in the next day (the rise labelled at the reading that closes it)
    assert k["value"] == pytest.approx(known, abs=27 * 0.05), (k["value"], known)
    assert e["kwh"] == pytest.approx(known, abs=0.05), (e["kwh"], known)
    # to now: the Energy view counts today so far and its range says it is in progress; the KPI leaves today out.
    # "Now" is pinned inside the data laid down (END is taken when the module loads, the readings run to END + 1 h):
    # a suite that crossed New York midnight after loading this module had the real today a day past END
    # (suite-audit3-f875e1e)
    at = (END + timedelta(minutes=30)).astimezone(UTC)
    _pin_now(monkeypatch, at)
    rng = _rng(a, END + timedelta(days=1))
    assert energy.summary(app, rng, None)["resolved"]["partial"] is True
    k = next(x for x in kpis.kpi(app, "Meter kWh a day", rng, now=at)["sites"] if x["site"] == site)
    assert k["excluded_days"] == 1 and "in progress, left out" in k["data_says"], k


def test_a_limited_persons_own_costs_are_the_same_as_an_admins(live):
    """#594: hiding the other sites' tariffs changes no figure of their own site."""
    from baler import haystack_api as ha
    from baler.single import energy

    app, base, hdr, s1 = live
    mine = energy.save_tariff(app, {"name": "Riverside own", "energy_rate": 0.17})["id"]
    before = dict(energy.tariff_for_sites(app, [s1]))[s1]
    energy.assign(app, s1, mine)
    energy.save_tariff(app, {"name": "Northgate only", "energy_rate": 0.31})
    app.accounts.create_user("riverside@example.com", "correct-horse-9", "viewer", sites=[ha.ref_to_uri(s1)])
    try:
        q = {"range": _rng(MID, END)}
        full = requests.get(base + "/energy", headers=hdr(), params=q).json()
        own = requests.get(base + "/energy", headers=hdr("riverside@example.com"), params=q).json()
        assert [r["dis"] for r in own["sites"]] == ["Riverside Hospital"]
        want = next(r for r in full["sites"] if r["dis"] == "Riverside Hospital")
        assert want["cost"] > 0
        assert {k: own["sites"][0][k] for k in ("kwh", "cost", "cost_energy", "tariff")} == {
            k: want[k] for k in ("kwh", "cost", "cost_energy", "tariff")}
        got = requests.get(base + "/energy/tariffs", headers=hdr("riverside@example.com")).json()
        assert [t["name"] for t in got] == ["Riverside own"]
    finally:
        energy.assign(app, s1, before["id"] if before and not before["default"] else None)


def test_a_savings_report_can_be_worked_out_again_from_itself(live, monkeypatch):
    """#547: only the CSV report is read here: the model fitted again on its baseline days, the expected use from its
    coefficients and each day's weather, the saving, its uncertainty and its money."""
    import csv
    import io
    import re

    import numpy as np

    _, base, hdr, s1 = live
    flat = requests.post(base + "/energy/tariffs", headers=hdr(), json={"name": "Report", "energy_rate": 0.2}).json()
    requests.post(base + "/energy/sites", headers=hdr(), json={"site": s1, "tariff_id": flat["id"]})
    q = {"site": s1, "baseline": _rng(START, MID), "range": _rng(MID, END), "format": "csv"}
    try:
        got = requests.get(base + "/reports/savings", headers=hdr("viewer@example.com"), params=q)
        monkeypatch.setenv("BALER_HIDE_TARIFF_RATES", "1")
        hidden = requests.get(base + "/reports/savings", headers=hdr(), params=q).text
    finally:
        requests.delete(base + f"/energy/tariffs/{flat['id']}", headers=hdr())
    assert got.headers["Content-Disposition"].endswith('.csv"')
    assert "0.2 USD per kWh" in got.text and "0.2 USD per kWh" not in hidden and "rates are hidden" in hidden
    parts, name = {}, None
    rows = list(csv.reader(io.StringIO(got.text.lstrip("\ufeff"))))
    for prev, row in zip([[]] + rows, rows):
        if not prev and row:
            name = row[0]
            parts[name] = []
        elif row:
            parts[name].append(row)
    find = lambda k: next(v for n, v in parts.items() if n.startswith(k))
    co = {r[0]: float(r[1]) for r in find("How the figure")[-2:]}
    assert list(co) == ["intercept", "per HDD"]
    train = [r for r in find("Each day of the baseline") if re.match(r"\d{4}-", r[0])]
    days = [r for r in find("Each day of the report") if re.match(r"\d{4}-", r[0])]
    assert len(train) == len(days) == 14
    X = np.array([[1, float(r[2])] for r in train])
    y = np.array([float(r[3]) for r in train])
    assert np.linalg.lstsq(X, y, rcond=None)[0] == pytest.approx(list(co.values()), rel=1e-3)
    expected = [co["intercept"] + co["per HDD"] * float(r[2]) for r in days]
    assert expected == pytest.approx([float(r[3]) for r in days], abs=0.11)
    saved = sum(expected) - sum(float(r[4]) for r in days)
    said = " ".join(" ".join(r) for r in find("Result")).replace(",", "")
    assert float(re.search(r"Saved ([\d.]+) kWh", said)[1]) == pytest.approx(saved, abs=2)
    assert float(re.search(r"Saved: ([\d.]+) USD", said)[1]) == pytest.approx(saved * 0.2, abs=0.4)
