"""Weather on single-node (baler.single.weather) against a stand-in for
Open-Meteo: a site's coordinates give it a weather station with temp and
humidity points under the site, history lands hourly, a re-sync writes
nothing twice, the console has degree days, and failures are recorded."""

from __future__ import annotations

import json
import threading
from datetime import datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import ClassVar
from urllib.parse import parse_qs, urlparse

import pytest

oh = pytest.importorskip("openhay")
pytest.importorskip("pyoxigraph")
pytest.importorskip("pandas")
requests = pytest.importorskip("requests")

import synthetic_dataset as dataset

UTC = timezone.utc


class _Meteo(BaseHTTPRequestHandler):
    """Hourly temperature 10 + (hour of day) / 2 and humidity 50, for the asked days."""
    asks: ClassVar[list] = []
    fail = False

    def do_GET(self):
        q = {k: v[0] for k, v in parse_qs(urlparse(self.path).query).items()}
        _Meteo.asks.append(q)
        if _Meteo.fail:
            self.send_response(503)
            self.end_headers()
            return
        now = datetime.now(UTC).replace(minute=0, second=0, microsecond=0)
        if "start_date" in q:
            t0 = datetime.fromisoformat(q["start_date"]).replace(tzinfo=UTC)
        else:
            t0 = (now - timedelta(days=int(q["past_days"]))).replace(hour=0)
        hours = [t0 + timedelta(hours=i) for i in range(int((now + timedelta(days=1) - t0).total_seconds() // 3600))]
        body = json.dumps({"hourly": {"time": [int(t.timestamp()) for t in hours],
                                      "temperature_2m": [10 + t.hour / 2 for t in hours],
                                      "relative_humidity_2m": [50 for _ in hours]}}).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *a):
        pass


@pytest.fixture(scope="module")
def live(tmp_path_factory):
    from baler.haystack_import import import_records
    from baler.single.app import App, make_server

    app = App(tmp_path_factory.mktemp("weather"), graph_in_memory=True)
    import_records(app.store, [oh.from_hayson(r) for r in json.loads(json.dumps(dataset.records(dataset.SMALL)))],
                   "site")
    app.accounts.create_user("admin@example.com", "correct-horse-9", "admin")
    srv, meteo = make_server(app, "127.0.0.1", 0), ThreadingHTTPServer(("127.0.0.1", 0), _Meteo)
    for s in (srv, meteo):
        threading.Thread(target=s.serve_forever, daemon=True).start()
    mp = pytest.MonkeyPatch()
    mp.setenv("BALER_OPENMETEO_URL", f"http://127.0.0.1:{meteo.server_address[1]}/v1/forecast")
    mp.setenv("BALER_OPENMETEO_ARCHIVE_URL", f"http://127.0.0.1:{meteo.server_address[1]}/v1/archive")
    base = f"http://127.0.0.1:{srv.server_address[1]}"
    tok = requests.post(base + "/auth/login", json={"email": "admin@example.com", "password": "correct-horse-9"}).json()
    yield app, base, {"Authorization": f"Bearer {tok['token']}"}
    mp.undo()
    for s in (srv, meteo):
        s.shutdown()
    app.close()


def _ensure_synced(app, base, h):
    """Each test can run alone (xdist splits modules): a site with weather."""
    if not requests.get(base + "/weather", headers=h).json():
        site = app.backend.read_filter("site", None)[0]
        requests.post(base + "/weather/sites", headers=h, json={"site": site["id"].id, "lat": 42.36, "lon": -71.06,
                                                                "units": "imperial"})
    if not app.backend.read_filter("weather and air and temp", None):
        requests.post(base + "/weather/sync", headers=h, json={})


def test_a_site_with_coordinates_gets_hourly_weather(live):
    from baler import haystack_api as ha
    from baler.single import history as hist

    app, base, h = live
    assert requests.get(base + "/weather", headers=h).json() == []  # no site has coordinates yet
    site = app.backend.read_filter("site", None)[0]
    r = requests.post(base + "/weather/sites", headers=h, json={"site": site["id"].id, "lat": 42.36, "lon": -71.06,
                                                               "units": "imperial"})
    assert r.status_code == 200, r.text
    sync = requests.post(base + "/weather/sync", headers=h, json={}).json()
    assert site["id"].id in sync, sync
    got = sync[site["id"].id]
    assert got["ok"] and got["samples"] > 2 * 24 * 90, got
    assert _Meteo.asks[-1]["past_days"] == "92" and _Meteo.asks[-1]["temperature_unit"] == "fahrenheit"
    pts = app.backend.read_filter("weather and air and temp and sensor", None)
    assert len(pts) == 1
    p = pts[0]
    assert p["siteRef"].id == site["id"].id and p["unit"] == "°F" and "equipRef" in p
    assert "weatherStation" in app.backend.read_filter("weatherStation", None)[0]
    uri = ha.ref_to_uri(p["id"].id)
    with app.pool.connection() as conn:
        n1 = len(hist.read_arrays(conn, uri, 0, 2**42)[0])
    assert n1 == got["samples"] // 2
    # a later sync asks for 3 days and adds nothing it already has
    again = requests.post(base + "/weather/sync", headers=h, json={"site": site["id"].id}).json()[site["id"].id]
    assert again["ok"] and _Meteo.asks[-1]["past_days"] == "3"
    with app.pool.connection() as conn:
        assert len(hist.read_arrays(conn, uri, 0, 2**42)[0]) == n1
    # the archive, for older history
    old = requests.post(base + "/weather/sync", headers=h, json={"start": (datetime.now(UTC) - timedelta(days=120))
                                                                .date().isoformat()}).json()[site["id"].id]
    assert old["ok"] and "start_date" in _Meteo.asks[-1]
    with app.pool.connection() as conn:
        assert len(hist.read_arrays(conn, uri, 0, 2**42)[0]) > n1 + 24 * 25
    listed = requests.get(base + "/weather", headers=h).json()
    assert listed[0]["last_ok"] is True and listed[0]["from"] == "set"


def test_degree_days_in_the_console(live):
    app, base, h = live
    _ensure_synced(app, base, h)
    code = ("oat = his_read(read_all('weather and air and temp'), '2026-12-01')\n"
            "dd = degree_days(oat, base=65, kind='heating')\n"
            "dd.tail(3)")
    r = requests.post(base + "/script/run", headers=h, json={"code": code}).json()
    assert r["ok"], r
    # each full day's mean is 10 + 11.5/2 = 15.75 °F: 65 - 15.75 = 49.25 heating degree days
    assert 49.25 in [row[0] for row in r["rows"]]
    cool = requests.post(base + "/script/run", headers=h, json={
        "code": "degree_days(his_read(read_all('weather and air and temp'), '2026-12-01'), 65, 'cooling').sum()"}).json()
    assert cool["ok"] and cool["value"] == 0


def test_a_failed_sync_is_recorded(live):
    app, base, h = live
    _ensure_synced(app, base, h)
    _Meteo.fail = True
    try:
        res = requests.post(base + "/weather/sync", headers=h, json={}).json()
        assert all(not v["ok"] and "503" in v["error"] for v in res.values())
        assert requests.get(base + "/weather", headers=h).json()[0]["last_ok"] is False
    finally:
        _Meteo.fail = False
    assert requests.post(base + "/weather/sites", headers=h, json={"site": "nope", "lat": 1, "lon": 1}).status_code == 404
    assert requests.post(base + "/weather/sites", headers=h, json={"site": "x", "lat": 100, "lon": 1}).status_code == 400



def test_weather_points_read_in_their_sites_tz(live):
    """QA tz 12: the station's points were made with tz UTC while the site was New_York. They now
    carry no tz of their own and read in the site's; one made UTC by an earlier version is put
    right at the next sync."""
    from baler import haystack_api as ha
    from baler import record_edit

    app, base, h = live
    _ensure_synced(app, base, h)
    for p in app.backend.read_filter("weather and air and sensor", None):
        site = app.backend.read_ids([p["siteRef"]])[0]
        assert site["tz"] == "New_York" and p["tz"] == "New_York", (p["dis"], p["tz"])
        hs = p.get("hisEnd")
        assert hs is None or hs.tzinfo.key == "America/New_York"
    temp = app.backend.read_filter("weather and air and temp and sensor", None)[0]
    uri = ha.ref_to_uri(temp["id"].id)
    record_edit.apply_edit(app.store, uri, {"set": {"tz": "UTC"}})  # as made before
    assert app.backend.read_ids([temp["id"]])[0]["tz"] == "UTC"
    requests.post(base + "/weather/sync", headers=h, json={})
    assert app.backend.read_ids([temp["id"]])[0]["tz"] == "New_York"


def test_old_utc_station_points_are_put_right_at_start_without_a_sync(tmp_path):
    """QA tz 12 follow-up: on the demo the stored UTC stayed, because the sync that removes it is up to an
    hour away (and never comes for a simulated station). Start-up removes it; other UTC records stay."""
    from baler import record_edit
    from baler.single import weather as wx
    from baler.single.app import App

    app = App(str(tmp_path), graph_in_memory=True)
    record_edit.create_record(app.store, "site", "urn:site:s", {"dis": "s", "tags": {"tz": "New_York"}}, None)
    temp, hum = wx._ensure_station(app, "urn:site:s", "s")
    other = "urn:point:mine"
    record_edit.create_record(app.store, "point", other, {"dis": "mine", "tags": {"weather": True, "tz": "UTC"}},
                              "urn:site:s")
    for uri in (temp, hum):
        record_edit.apply_edit(app.store, uri, {"set": {"tz": "UTC"}})  # as made before Dec 22
    assert wx._stored(app, temp, "tz") == "UTC"
    assert wx.fix_old_tz(app) == 2
    assert wx._stored(app, temp, "tz") is None and wx._stored(app, hum, "tz") is None
    assert wx._stored(app, other, "tz") == "UTC"
    recs = {r["dis"]: r for r in app.backend.read_filter("weather and sensor", None)}
    assert recs["s outside air temp"]["tz"] == "New_York"
    assert wx.fix_old_tz(app) == 0


def test_a_sites_weather_says_its_source_what_it_loses_and_how_its_own_sensor_compares(live):
    """#536: a site without weather names what it goes without; Open-Meteo's is called an estimate wherever its
    degree days are; and the site's outdoor air sensor is compared with it, in one unit."""
    from baler import haystack_api as ha
    from baler import record_edit
    from baler.single import dashboards, energy, history, weather

    app, base, h = live
    _ensure_synced(app, base, h)

    def about(ref):
        return requests.get(base + "/weather/site", headers=h, params={"site": ref}).json()

    with_wx = weather.sites(app)[0]
    oat = "urn:point:test/roof-oat"
    record_edit.create_record(app.store, "point", oat, {"dis": "Roof OAT", "tags": {
        "outside": True, "air": True, "temp": True, "sensor": True, "kind": "Number", "unit": "°F"}}, with_wx["site_uri"])
    _e, temp, _h = weather.station_uris(with_wx["site_uri"])
    now = int(datetime.now(UTC).timestamp() * 1000)
    with app.pool.connection() as conn:
        ts, vals = history.read_arrays(conn, temp, now - 3 * 86_400_000, now)
        # two degrees C above the weather, in °F, and one bad hour 12 above
        history.write_point_values(conn, [(oat, (float(v) + (12 if i == 5 else 2)) * (1 if with_wx["units"] == "imperial" else 1.8)
                                           + (0 if with_wx["units"] == "imperial" else 32), int(t), "°F")
                                          for i, (t, v) in enumerate(zip(ts, vals))])
    got = about(with_wx["site_ref"])
    row = next(c for c in got["compare"] if c["dis"] == "Roof OAT")
    assert got["source"] == "open-meteo" and got["kind"] == "estimated" and "not measured" in got["says"] and got["loses"] == []
    assert row["hours"] >= 48 and 2.0 <= row["mean_diff"] <= 2.3 and row["max_diff"] == 12.0, row

    record_edit.create_record(app.store, "site", "urn:site:bare", {"dis": "Bare", "tags": {"tz": "UTC"}}, None)
    bare = about(ha.uri_to_ref("urn:site:bare"))
    assert bare["source"] == "none" and "heating and cooling degree days" in bare["loses"] and bare["compare"] == []
    assert requests.get(base + "/weather/site", headers=h, params={"site": "nope"}).status_code == 404

    # and beside every degree day: the energy rows, and the printed report's
    r = next(x for x in energy.summary(app, "last7Days", [with_wx["site_ref"]])["sites"])
    assert r["weather_kind"] == "estimated"
    assert dashboards._dd({**r, "dd_not_judged": None, "hdd": 5.0, "degree_day_unit": "°F·day"}, "hdd").endswith("°F·day (estimated weather)")
    assert weather.kind({"weatherSimulated": True}, temp) == "simulated" and weather.kind({}, "urn:point:own/oat") is None
