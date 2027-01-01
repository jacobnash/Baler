"""QA regression 9, the small ones, through the real single-node server:

- Accept: application/json;v=9 was served as Hayson (v4): a version Baler doesn't write is a 406.
- /faults?range= (empty) was read as the past week: an error, as hisRead gives.
- A future month across sites in three zones read 05:00 to 06:00 UTC (New York's midnight to Chicago's):
  empty, and the multi-zone span says what its start and end are.
- OPTIONS answered 204 without Allow.
(The schedule messages are in test_single_writes_audit.py.)
"""

from __future__ import annotations

import threading
from datetime import datetime, timedelta, timezone

import pytest

oh = pytest.importorskip("openhay")
requests = pytest.importorskip("requests")

PW = "regression-9-password"


@pytest.fixture(scope="module")
def srv(tmp_path_factory):
    from baler.haystack_import import import_records
    from baler.single.app import App, make_server

    app = App(tmp_path_factory.mktemp("r9"), graph_in_memory=True)
    m = oh.MARKER
    import_records(app.store, [
        {"id": oh.Ref("ny"), "site": m, "dis": "NY", "tz": "New_York"},
        {"id": oh.Ref("chi"), "site": m, "dis": "Chicago", "tz": "Chicago"},
        {"id": oh.Ref("la"), "site": m, "dis": "LA", "tz": "Los_Angeles"},
    ], "r9")
    app.accounts.create_user("admin@example.com", PW, "admin")
    server = make_server(app, "127.0.0.1", 0)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    base = f"http://127.0.0.1:{server.server_address[1]}"
    tok = requests.post(base + "/auth/login", json={"email": "admin@example.com", "password": PW}).json()["token"]
    yield app, base, {"Authorization": f"Bearer {tok}"}
    server.shutdown()
    app.close()


def test_a_json_version_baler_does_not_write_is_a_406(srv):
    _app, base, hdr = srv
    r = requests.get(base + "/api/about", headers={**hdr, "Accept": "application/json;v=9"})
    assert r.status_code == 406 and "v=3 or v=4" in r.text, (r.status_code, r.text[:200])
    for accept, kind in (("application/json;v=4", "application/json"), ("application/json;v=3", "application/json"),
                         ("application/json;v=9, text/zinc;q=0.5", "text/zinc")):
        r = requests.get(base + "/api/about", headers={**hdr, "Accept": accept})
        assert r.status_code == 200 and r.headers["Content-Type"].startswith(kind), (accept, r.headers)


def test_an_empty_fault_range_is_an_error_not_a_week(srv):
    _app, base, hdr = srv
    r = requests.get(base + "/faults", params={"range": ""}, headers=hdr)
    assert r.status_code == 400 and r.json()["error"].startswith("range is empty"), r.text
    assert requests.get(base + "/faults", headers=hdr).status_code == 200  # left out: the past week, as ever


def test_a_future_month_across_three_zones_is_empty_and_the_span_says_what_it_is(srv):
    from baler.single import ranges

    app, base, hdr = srv
    now = datetime(2026, 12, 22, 12, tzinfo=timezone.utc)
    r = ranges.resolve_sites(app, "2027-02", now=now)
    assert r["zones"] == ["America/Chicago", "America/Los_Angeles", "America/New_York"]
    # by hand: 1 Feb 2027 00:00 New York is 05:00 UTC; Chicago 06:00; LA 08:00. Nothing has begun: empty
    assert r["start"] == datetime(2027, 2, 1, 5, tzinfo=timezone.utc).timestamp()
    assert r["end"] == r["start"]
    assert r["note"].startswith("sites in 3 time zones")
    past = ranges.resolve_sites(app, "2026-11", now=now)  # a whole past month: New York's start to LA's end
    assert past["start"] == datetime(2026, 11, 1, 4, tzinfo=timezone.utc).timestamp()
    assert past["end"] == datetime(2026, 12, 1, 8, tzinfo=timezone.utc).timestamp()
    future = f"{datetime.now(timezone.utc) + timedelta(days=40):%Y-%m}"  # a month after today's, on the real clock
    f = requests.get(base + "/faults", params={"range": future}, headers=hdr).json()
    assert f["start"] == f["end"] and f["rows"] == []


@pytest.mark.parametrize(("path", "allow"), [
    ("/faults", "GET, HEAD, OPTIONS"), ("/writes", "GET, POST, HEAD, OPTIONS"),
    ("/calendar", "GET, POST, HEAD, OPTIONS"), ("/api/read", "GET, POST, HEAD, OPTIONS"),
])
def test_options_says_what_a_path_allows(srv, path, allow):
    _app, base, _hdr = srv
    r = requests.options(base + path)
    assert r.status_code == 204 and r.headers.get("Allow") == allow, (path, r.status_code, r.headers)
    assert requests.options(base + "/no/such/path").status_code == 404
