"""Degree-day base per jurisdiction (item 3b): 65 °F in the US, 15.5 °C in the UK, from the site's
geoCountry (weather.DD_BASES), in the weather point's own unit. A site with no known jurisdiction is
"not judged: degree-day base unknown": no base is guessed, and none from an "F" in a unit's name."""
from __future__ import annotations

import json
import threading
from datetime import datetime, timedelta, timezone

import pytest

oh = pytest.importorskip("openhay")
pytest.importorskip("pyoxigraph")
pd = pytest.importorskip("pandas")
requests = pytest.importorskip("requests")

import synthetic_dataset as dataset

UTC = timezone.utc
U = "urn:point:haystack/site/"
END = datetime.now(UTC).replace(hour=0, minute=0, second=0, microsecond=0)
START = END - timedelta(days=7)


def test_bases_are_per_jurisdiction_in_the_points_unit():
    from baler.single import weather

    assert weather.dd_base_for("US", "°F") == 65.0
    assert weather.dd_base_for("GB", "°C") == 15.5
    assert weather.dd_base_for("United Kingdom", "°C") == 15.5
    assert weather.dd_base_for("GB", "°F") == pytest.approx(59.9, abs=0.01)  # 15.5 °C, said in °F
    assert weather.dd_base_for("US", "°C") == pytest.approx(18.33, abs=0.01)
    assert weather.dd_base_for(None, "°F") is None and weather.dd_base_for("ZZ", "°C") is None
    # Canada's 18 °C had no primary source: unknown, not a guess; Sweden: a known base, its method not implemented
    assert weather.dd_base_for("CA", "°C") is None and weather.dd_not_judged("CA") == \
        "degree-day base unknown: Baler has none for this site's country (geoCountry CA)"  # #496: it has a country
    assert weather.dd_not_judged(None) == weather.dd_not_judged(float("nan")) == weather.dd_not_judged(" ") == weather.UNKNOWN_BASE
    assert weather.dd_base_for("SE", "°C") is None
    assert weather.dd_not_judged("Sweden", "°C").startswith("degree-day method not yet implemented (SE)")
    assert weather.dd_base_for("US", "kW") is None and weather.dd_base_for("US", None) is None


def test_degree_days_never_guess_a_base():
    from baler.single import weather

    temps = pd.Series([10.0] * 24, index=pd.date_range("2026-01-01", periods=24, freq="1h", tz="UTC"))
    for f in (weather.degree_days,):  # runner's script API degree_days() is this one, passed through
        with pytest.raises(ValueError, match="degree-day base unknown"):
            f(temps)
        with pytest.raises(ValueError, match="degree-day base unknown"):
            f(temps, unit="°F")  # a unit alone is no jurisdiction
        assert float(f(temps, unit="°C", country="GB").iloc[0]) == pytest.approx(5.5)
        assert float(f(temps, base=12.0).iloc[0]) == pytest.approx(2.0)


# (Riverside's country, its weather unit, Northgate's country, its weather unit)
CASES = {"uk": ("GB", "°C", None, "°F"), "us_se": ("US", "fahrenheit", "SE", "°C")}


@pytest.fixture(scope="module", params=sorted(CASES))
def live(tmp_path_factory, request):
    from baler import haystack_api as ha
    from baler.haystack_import import import_records
    from baler.single import history as hist
    from baler.single import weather
    from baler.single.app import App, make_server

    recs = json.loads(json.dumps(dataset.records(dataset.SMALL)))
    c1, u1, c2, u2 = CASES[request.param]
    for r in recs:
        if r.get("dis") in ("Riverside Hospital", "Northgate Clinic"):
            c = c1 if r["dis"] == "Riverside Hospital" else c2
            r.pop("geoCountry", None)
            if c:
                r["geoCountry"] = c
    app = App(tmp_path_factory.mktemp("ddbase"), graph_in_memory=True)
    import_records(app.store, [oh.from_hayson(r) for r in recs], "site")
    app.accounts.create_user("admin@example.com", "correct-horse-9", "admin")
    sites = {r["dis"]: r["id"].id for r in app.backend.read_filter("site", 10)}
    t1, _ = weather._ensure_station(app, ha.ref_to_uri(sites["Riverside Hospital"]), "Riverside Hospital")
    t2, _ = weather._ensure_station(app, ha.ref_to_uri(sites["Northgate Clinic"]), "Northgate Clinic")
    rows, t = [], START
    while t < END:
        rows += [(U + "s1.mtr1.kw", 50.0, t, "kW"), (U + "s2.mtr1.kw", 10.0, t, "kW"),
                 (t1, 10.0 if c1 == "GB" else 50.0, t, u1),   # 5.5 heating degrees a day under 15.5 °C; 15 under 65 °F
                 (t2, 50.0 if c2 is None else 10.0, t, u2)]   # a Fahrenheit unit is no jurisdiction
        t += timedelta(minutes=15)
    with app.pool.connection() as conn:
        hist.write_point_values(conn, rows)
    srv = make_server(app, "127.0.0.1", 0)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    base = f"http://127.0.0.1:{srv.server_address[1]}"
    tok = requests.post(base + "/auth/login", json={"email": "admin@example.com",
                                                     "password": "correct-horse-9"}).json()["token"]
    yield base, {"Authorization": f"Bearer {tok}"}, request.param
    srv.shutdown()
    app.close()


def test_a_uk_site_uses_15_5_c_and_a_site_with_no_country_is_not_judged(live):
    base, hdr, case = live
    if case != "uk":
        pytest.skip("the UK case")
    rng = f"{START.date()}..{(END - timedelta(days=1)).date()}"
    e = requests.get(base + "/energy", headers=hdr, params={"range": rng}).json()
    rows = {r["dis"]: r for r in e["sites"]}
    uk, none = rows["Riverside Hospital"], rows["Northgate Clinic"]
    assert uk["dd_base"] == 15.5 and uk["dd_base_unit"] == "°C" and uk["degree_day_unit"] == "°C·day"
    assert uk["hdd"] == pytest.approx(5.5 * 7, abs=0.5) and uk["cdd"] == 0
    assert "dd_not_judged" not in uk
    assert none["hdd"] is None and none["cdd"] is None and none["dd_base"] is None
    assert none["dd_not_judged"].startswith("degree-day base unknown")


def test_a_swedish_site_says_its_method_is_not_implemented_and_the_label_is_the_units_own(live):
    """Item 4: Sweden's base is known (17 °C, SMHI) but its method has monthly cut-offs: not judged with that
    reason, not "unknown" and not plain subtraction. A US site trended in "fahrenheit" is labelled °F·day from the
    unit's name (before: "°C·day", as "fahrenheit" has no capital F)."""
    from baler.single import weather

    base, hdr, case = live
    if case != "us_se":
        pytest.skip("the US / Sweden case")
    rng = f"{START.date()}..{(END - timedelta(days=1)).date()}"
    rows = {r["dis"]: r for r in requests.get(base + "/energy", headers=hdr, params={"range": rng}).json()["sites"]}
    us, se = rows["Riverside Hospital"], rows["Northgate Clinic"]
    assert us["dd_base"] == 65.0 and us["degree_day_unit"] == "°F·day" and us["hdd"] == pytest.approx(15 * 7, abs=1)
    assert se["hdd"] is None and se["dd_not_judged"] == weather.DD_METHOD_PENDING["SE"]["why"]
    assert not se["dd_not_judged"].startswith("degree-day base unknown")
