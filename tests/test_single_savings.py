"""The savings pages: a building confirmed open (#608), the savings report with money (#547), every site against its
baseline and a budget (#549), the holiday shutdown check (#561) and what isn't measured (#521). Two buildings on known
use, so each figure can be worked out by hand."""

from __future__ import annotations

import json
import math
import threading
from datetime import date, datetime, timedelta
from zoneinfo import ZoneInfo

import pytest

oh = pytest.importorskip("openhay")
pytest.importorskip("pyoxigraph")
pytest.importorskip("pandas")
requests = pytest.importorskip("requests")

import synthetic_dataset as dataset
from test_single_site_access import REF, SITE, call, two  # noqa: F401 - the two-site install

NY = ZoneInfo("America/New_York")
FIRST, LAST = date(2026, 1, 5), date(2026, 4, 12)
BREAK = (date(2026, 3, 16), date(2026, 3, 22))  # a week at weekend use in both buildings
BASE, WEEK = "2026-01-05..2026-03-08", "2026-03-16..2026-03-22"


def kwh(d: date) -> float:
    """A day's use: 2,400 kWh on a working day, 960 at a weekend and in the break, with a small wobble."""
    low = d.weekday() >= 5 or BREAK[0] <= d <= BREAK[1]
    return (960.0 if low else 2400.0) + 24 * math.sin((d - FIRST).days)


@pytest.fixture(scope="module")
def live(tmp_path_factory):
    from baler.haystack_import import import_records
    from baler.single import history
    from baler.single.app import App, make_server

    app = App(tmp_path_factory.mktemp("savings"), graph_in_memory=True)
    import_records(app.store, [oh.from_hayson(r) for r in json.loads(json.dumps(dataset.records(dataset.SMALL)))], "site")
    for who in ("admin", "operator", "viewer"):
        app.accounts.create_user(f"{who}@example.com", "correct-horse-9", who)
    rows, d = [], FIRST
    while d <= LAST:
        t0 = datetime(d.year, d.month, d.day, tzinfo=NY)
        for i in range(24):  # a reading ends its hour
            t = datetime.fromtimestamp(t0.timestamp() + 3600 * (i + 1), NY)
            rows += [(f"urn:point:haystack/site/{s}.mtr1.kw", kwh(d) / 24 * f, t, "kW") for s, f in (("s1", 1.0), ("s2", 0.5))]
        d += timedelta(days=1)
    with app.pool.connection() as conn:
        history.write_point_values(conn, rows)
    srv = make_server(app, "127.0.0.1", 0)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    base, toks = f"http://127.0.0.1:{srv.server_address[1]}", {}

    def ask(who, method, path, body=None, **params):
        if who not in toks:
            toks[who] = requests.post(base + "/auth/login", json={"email": f"{who}@example.com", "password": "correct-horse-9"}).json()["token"]
        return requests.request(method, base + path, headers={"Authorization": f"Bearer {toks[who]}"}, json=body, params=params, timeout=120)
    ids = {r["dis"]: r["id"].id for r in app.backend.read_filter("site", None)}
    yield app, ask, ids["Riverside Hospital"], ids["Northgate Clinic"]
    srv.shutdown()
    app.close()


def test_a_building_recorded_as_open_gets_its_normal_result_and_says_who_confirmed_it(live):
    _app, ask, s1, _s2 = live
    q = {"site": s1, "baseline": BASE, "range": WEEK}
    # the days after the break are in the calendar's future for this comparison: it reads as a break between normal days
    before = ask("viewer", "GET", "/energy/baseline", **q).json()["report"]
    assert before["finding"] is False and before["verdict"].startswith("No saving shown") and before["occupancy"] == []
    rec = {"site": s1, "from": "2026-03-16", "to": "2026-03-20", "note": "open as usual, new setback"}
    assert ask("operator", "POST", "/energy/open", rec).status_code == 403
    for bad in ({"note": " "}, {"to": "2999-01-01"}, {"site": "nope"}, {"from": "x"}):
        assert ask("admin", "POST", "/energy/open", {**rec, **bad}).status_code == 400, bad
    cal = ask("admin", "POST", "/calendar", {"site": s1, "from": "2026-03-18", "kind": "closed"}).json()["added"][0]
    assert "has 2026-03-18 as closed" in ask("admin", "POST", "/energy/open", rec).json()["error"]
    ask("admin", "DELETE", f"/calendar/{cal['id']}")
    made = ask("admin", "POST", "/energy/open", rec).json()
    try:
        r = ask("admin", "GET", "/energy/baseline", **q).json()["report"]
        # expected 5 working days and a weekend; used 7 days at 960: 5 x 1,440 less, the wobble aside
        assert r["finding"] is True and r["savings_kwh"] == pytest.approx(5 * 1440, abs=60), r["verdict"]
        assert r["verdict"].startswith("Saved ")
        assert r["checks"][0]["ok"] is True and "5 low days on which the building was confirmed open" in r["checks"][0]["value"]
        (says,) = r["occupancy_says"]
        assert says.startswith("2026-03-16 to 2026-03-20: confirmed open and occupied by admin@example.com on 20") and "new setback" in says
        seen = ask("viewer", "GET", "/energy/baseline", **q)
        assert "by an admin on" in seen.json()["report"]["occupancy_says"][0] and "admin@example.com" not in seen.text
        assert "admin@example.com" not in ask("viewer", "GET", "/energy/open", site=s1).text
        audit = _app.accounts.changes(5)
        assert any(c["event"] == "building recorded as open" and c["target"] == s1 for c in audit)
    finally:
        assert ask("admin", "DELETE", f"/energy/open/{made['id']}").json() == {"deleted": True}
    assert ask("viewer", "GET", "/energy/baseline", **q).json()["report"]["finding"] is False
    assert ask("admin", "DELETE", f"/energy/open/{made['id']}").status_code == 404


def test_open_records_are_the_callers_sites_only(two):  # noqa: F811
    from baler import haystack_api as ha

    body = {"site": ha.uri_to_ref(SITE["zulu"]), "from": "2026-01-05", "note": "open"}
    made = call(two, "admin", "POST", "/energy/open", body)
    assert made.status_code == 200, made.text
    assert call(two, "viewer", "GET", "/energy/open").json() == []
    assert call(two, "viewer", "GET", f"/energy/open?site={body['site']}").status_code == 404
    call(two, "admin", "DELETE", f"/energy/open/{made.json()['id']}")


def test_a_savings_report_prices_the_saving_and_an_unreliable_one_is_never_printed_as_one(live):
    _app, ask, s1, _s2 = live
    q = {"site": s1, "baseline": BASE, "range": WEEK}
    no = ask("viewer", "GET", "/reports/savings", **q)
    assert no.status_code == 200 and "<h1>No saving is shown: Riverside Hospital</h1>" in no.text
    for word in ("Saved", "Worth", "How the figure is worked out", "Each day of", "Expected (kWh)"):
        assert word not in no.text and word not in ask("viewer", "GET", "/reports/savings", format="csv", **q).text, word
    rec = ask("admin", "POST", "/energy/open", {"site": s1, "from": "2026-03-16", "to": "2026-03-20", "note": "new setback"}).json()
    flat = ask("admin", "POST", "/energy/tariffs", {"name": "Flat", "energy_rate": 0.2, "demand_rate": 9, "currency": "CAD"}).json()
    tou = ask("admin", "POST", "/energy/tariffs", {"name": "TOU", "energy_rate": 0.1, "currency": "CAD", "tou": [
        {"days": "weekdays", "from": "14:00", "to": "19:00", "rate": 0.3}]}).json()
    try:
        b = ask("viewer", "GET", "/energy/baseline", **q).json()
        assert b["money"]["value"] is None and "No tariff is set" in b["money"]["says"]
        ask("admin", "POST", "/energy/sites", {"site": s1, "tariff_id": flat["id"]})
        b = ask("viewer", "GET", "/energy/baseline", **q).json()
        kept = b["report"]["savings_kwh"]
        assert b["money"]["value"] == pytest.approx(kept * 0.2, abs=0.01) and b["money"]["estimated"] is False
        page = ask("admin", "GET", "/reports/savings", **q).text
        assert "<h1>Savings report: Riverside Hospital</h1>" in page and f"Saved: {kept * 0.2:,.2f} CAD ±" in page
        for words in ("IPMVP option C", "not confirmed", "confirmed open and occupied by admin@example.com", "Site calendar not used",
                      "Demand and fixed charges are not in this figure", "charges 9 CAD per kW", "Nothing else is adjusted for"):
            assert words in page, words
        # time-of-use: the period's own average rate, five hours of each weekday at 0.30, and said to be an estimate
        ask("admin", "POST", "/energy/sites", {"site": s1, "tariff_id": tou["id"]})
        use = [(d, kwh(d)) for d in (BREAK[0] + timedelta(days=i) for i in range(7))]
        rate = sum(v * ((19 * 0.1 + 5 * 0.3) / 24 if d.weekday() < 5 else 0.1) for d, v in use) / sum(v for _d, v in use)
        m = ask("viewer", "GET", "/energy/baseline", **q).json()["money"]
        assert m["value"] == pytest.approx(kept * rate, rel=1e-3) and m["estimated"] is True and "Estimated" in m["says"]
    finally:
        ask("admin", "DELETE", f"/energy/open/{rec['id']}")
        for t in (flat, tou):
            ask("admin", "DELETE", f"/energy/tariffs/{t['id']}")


def test_a_savings_report_is_the_callers_sites_only(two):  # noqa: F811
    from baler import haystack_api as ha

    q = f"&baseline={BASE}&range={WEEK}"
    r = call(two, "viewer", "GET", f"/reports/savings?site={ha.uri_to_ref(SITE['zulu'])}{q}")
    assert r.status_code == 404 and REF["zulu"] not in r.text
