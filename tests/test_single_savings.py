"""The savings pages: a building confirmed open (#608), the savings report with money (#547), every site against its
baseline and a budget (#549), the holiday shutdown check (#561) and what isn't measured (#521). Two buildings on known
use, so each figure can be worked out by hand."""

from __future__ import annotations

import json
import math
import os
import subprocess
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
from test_single_ui_browser import SCRIPT, _playwright

NY = ZoneInfo("America/New_York")
FIRST, LAST = date(2026, 1, 5), date(2026, 4, 12)
BREAK = (date(2026, 3, 16), date(2026, 3, 22))  # a week at weekend use in both buildings
BASE, WEEK = "2026-01-05..2026-03-08", "2026-03-16..2026-03-22"


SHIFT = date(2026, 3, 30)  # from here the hospital uses a tenth less and the clinic a fifth more


def share(site: str, d: date) -> float:
    return {"s1": 0.9 if d >= SHIFT else 1.0, "s2": 0.6 if d >= SHIFT else 0.5}[site]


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
        nxt = d + timedelta(days=1)
        hours = round((datetime(nxt.year, nxt.month, nxt.day, tzinfo=NY).timestamp() - t0.timestamp()) / 3600)
        for i in range(hours):  # a reading ends its hour; the day the clocks go forward has 23
            t = datetime.fromtimestamp(t0.timestamp() + 3600 * (i + 1), NY)
            rows += [(f"urn:point:haystack/site/{s}.mtr1.kw", kwh(d) / hours * share(s, d), t, "kW") for s in ("s1", "s2")]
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
    ask.base = base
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


LATER = "2026-03-30..2026-04-12"


def test_every_site_is_compared_in_one_step_and_an_unreliable_one_is_not_ranked(live):
    _app, ask, s1, s2 = live
    q = {"baseline": BASE, "range": LATER}
    rows = ask("viewer", "GET", "/energy/compare", **q).json()["sites"]
    assert [(r["dis"], r["rank"], r["ranked"]) for r in rows] == [("Northgate Clinic", 1, True), ("Riverside Hospital", 2, True)]
    assert [r["difference_pct"] for r in rows] == pytest.approx([20, -10], abs=1)
    for r in rows:  # the figure of the site's own comparison, the other way up
        one = ask("viewer", "GET", "/energy/baseline", site=r["site"], **q).json()["report"]
        assert (-r["difference_kwh"], r["uncertainty_kwh"], r["why"]) == (one["savings_kwh"], one["uncertainty_kwh"], one["verdict"])
    assert [r["site"] for r in ask("viewer", "GET", "/energy/compare", sites=s1, **q).json()["sites"]] == [s1]
    assert ask("viewer", "GET", "/energy/compare").status_code == 400
    ask("admin", "POST", "/energy/limits", {"site": s2, "cv_rmse_pct": 0.01, "nmbe_pct": 0.5, "source": "test", "reason": "test"})
    try:
        rows = ask("viewer", "GET", "/energy/compare", **q).json()["sites"]
    finally:
        ask("admin", "POST", "/energy/limits", {"site": s2, "cv_rmse_pct": None, "nmbe_pct": None, "reason": "test over"})
    assert [(r["site"], r["ranked"]) for r in rows] == [(s1, True), (s2, False)]
    assert rows[1]["why"].startswith("Not reliable enough") and "difference_kwh" not in rows[1] and "money" not in rows[1]


def test_a_yearly_budget_is_shown_against_use_and_on_the_committee_page(live):
    from baler.single import committee

    app, ask, s1, _s2 = live
    b = {"site": s1, "year": 2026, "kwh": 365000, "cost": None}
    assert ask("operator", "POST", "/energy/budget", b).status_code == 403
    for bad in ({"kwh": 0}, {"kwh": True}, {"year": "2026"}, {"site": "nope"}, {"cost": 100}):  # no tariff: no currency
        assert ask("admin", "POST", "/energy/budget", {**b, **bad}).status_code == 400, bad
    assert "No budget is recorded in Baler that covers these dates" in ask("viewer", "GET", "/reports/committee", range="2026-02").text
    assert ask("admin", "POST", "/energy/budget", b).status_code == 200
    (r,) = ask("viewer", "GET", "/energy/budget", year=2026).json()["sites"]
    used = sum(kwh(d) * share("s1", d) for d in (FIRST + timedelta(days=i) for i in range((LAST - FIRST).days + 1)))
    assert r["used_kwh"] == pytest.approx(used, abs=1) and r["kwh_pct"] == pytest.approx(100 * used / 365000, abs=0.1)
    assert r["cost_pct"] is None and any("readings for 98 whole days" in n for n in r["notes"])
    # February: 28 of the year's 365 days, so 28,000 kWh of the budget
    feb = sum(kwh(date(2026, 2, i)) for i in range(1, 29))
    assert committee.data(app, "2026-02", None)["budget"]["kwh"] == (1, pytest.approx(feb, abs=1), pytest.approx(28000))
    assert f"1 building used {feb:,.0f} of 28,000 kWh ({feb / 280:.0f} %)" in ask("viewer", "GET", "/reports/committee", range="2026-02").text
    assert ask("admin", "POST", "/energy/budget", {**b, "kwh": None}).json() == {"removed": True}
    assert ask("viewer", "GET", "/energy/budget", year=2026).json()["sites"] == []
    assert [c["event"] for c in app.accounts.changes(2)] == ["yearly energy budget set"] * 2


def test_comparisons_and_budgets_are_the_callers_sites_only(two):  # noqa: F811
    from baler import haystack_api as ha

    zulu = ha.uri_to_ref(SITE["zulu"])
    assert call(two, "admin", "POST", "/energy/budget", {"site": zulu, "year": 2026, "kwh": 5}).status_code == 200
    for path in (f"/energy/compare?baseline={BASE}&range={LATER}", "/energy/budget?year=2026"):
        r = call(two, "viewer", "GET", path)
        assert r.status_code == 200 and zulu not in r.text and "zulu" not in r.text.lower(), r.text
        assert call(two, "viewer", "GET", f"{path}&sites={zulu}").status_code == 404
    call(two, "admin", "POST", "/energy/budget", {"site": zulu, "year": 2026})


def test_each_building_is_said_to_have_shut_down_partly_or_not_with_the_extra_energy(live):
    """In the break the hospital's weekdays go from 2,400 to 960, its weekend level: shut down. A closure entered on five
    ordinary working days did not go down at all."""
    from baler.single import history

    app, ask, s1, s2 = live
    get = lambda who="viewer", a="2026-03-16", b="2026-03-22", **k: ask(who, "GET", "/energy/shutdown", **{"from": a, "to": b}, **k).json()["sites"]
    assert [r["result"] for r in get()] == ["no calendar"] * 2
    assert "Baler's own, not from a standard" in ask("viewer", "GET", "/energy/shutdown", **{"from": "2026-03-16", "to": "2026-03-22"}).json()["says"]
    t = ask("admin", "POST", "/energy/tariffs", {"name": "Flat", "energy_rate": 0.2}).json()
    ask("admin", "POST", "/energy/sites", {"site": s1, "tariff_id": t["id"]})
    fan = "urn:point:haystack/site/s1.ahu1.sfs"
    with app.pool.connection() as conn:  # the fan on for the first four days of the five
        t0 = datetime(2026, 2, 2, tzinfo=NY)
        history.write_point_values(conn, [(fan, i < 4 * 96, t0 + timedelta(minutes=15 * i), None) for i in range(5 * 96)])
        now = t0.timestamp()
        fid = conn.execute("INSERT INTO findings (site, number, kind, subject, title, class, state, first_seen, last_seen, created_at, updated_at) "
                           "VALUES (?, 7, 'manual', 'x', 'Fan on at night', 'energy', 'new', ?, ?, ?, ?)", (s1, now, now, now, now)).lastrowid
        aid = conn.execute("INSERT INTO alarms (rule_id, point_uri, message, severity, opened_at, cleared_at) VALUES ('r', ?, 'on', 'high', ?, ?)",
                           (fan, now, now + 4 * 86400)).lastrowid
        conn.execute("INSERT INTO finding_occurrences (finding_id, alarm_id, point_uri, opened_at, seen_at) VALUES (?, ?, ?, ?, ?)", (fid, aid, fan, now, now))
    try:
        ask("admin", "POST", "/calendar", [{"site": s1, "from": "2026-02-02", "to": "2026-02-06", "kind": "closed"},
                                           {"site": s1, "from": "2026-03-16", "to": "2026-03-22", "kind": "closed"}])
        by = {r["site"]: r for r in get()}
        assert by[s2]["result"] == "no calendar"
        # its earlier closure was no shut-down (2,400), so its weekends are the measure
        r = by[s1]
        assert r["result"] == "shut down" and "weekend days" in r["compared_with"] and r["extra_kwh"] < 120, r  # the wobble
        by = {r["site"]: r for r in get(a="2026-02-02", b="2026-02-06")}
        r = by[s1]
        week = [kwh(date(2026, 2, 2) + timedelta(days=i)) for i in range(5)]
        assert r["result"] == "did not" and r["days"] == 5 and r["actual_day_kwh"] == pytest.approx(sum(week) / 5, abs=0.1)
        assert r["extra_kwh"] == pytest.approx(sum(week) - 5 * r["shut_day_kwh"], abs=1) == pytest.approx(5 * 1440, abs=150)
        assert r["money"]["value"] == pytest.approx(r["extra_kwh"] * 0.2, abs=0.01)
        assert [(u["hours_on"], u["hours"]) for u in r["running"]] == [(96.0, 120.0)] and "AHU" in r["running"][0]["dis"]
        assert [(f["number"], f["title"]) for f in r["findings"]] == [(7, "Fan on at night")]
        assert {x["result"] for x in get(a="2026-01-12", b="2026-01-16")} == {"not closed then", "no calendar"}
        assert ask("viewer", "GET", "/energy/shutdown", **{"from": "2026-02-06", "to": "2026-02-02"}).status_code == 400
    finally:
        for e in ask("admin", "GET", "/calendar").json():
            ask("admin", "DELETE", f"/calendar/{e['id']}")
        ask("admin", "DELETE", f"/energy/tariffs/{t['id']}")


def test_a_building_part_way_down_is_partly_and_is_judged_by_its_own_earlier_closure():
    from baler.single import shutdown

    days = [(date(2026, 1, 5) + timedelta(days=i)).isoformat() for i in range(84)]
    level = lambda d: 400.0 if date.fromisoformat(d).weekday() >= 5 else 1000.0
    cal = {d: {"kind": "closed"} for d in days if "2026-01-19" <= d <= "2026-01-23" or "2026-02-16" <= d <= "2026-02-20"}
    def at(now, before=200.0):
        return shutdown.judge({d: (before if d < "2026-02" else now) if d in cal else level(d) for d in days}, cal, "2026-02-16", "2026-02-20")
    # working 1,000, shut 200: 600 is half way down, and 400 a day over five days is 2,000 extra
    r = at(600.0)
    assert (r["result"], r["down_pct"], r["extra_kwh"], r["compared_with"]) == ("partly", 50, 2000.0, "its earlier closures")
    assert [at(x)["result"] for x in (400.0, 401.0, 800.0, 801.0, 150.0)] == ["shut down", "partly", "partly", "did not", "shut down"]
    assert at(150.0)["extra_kwh"] == 0


def test_the_shutdown_check_is_the_callers_sites_only(two):  # noqa: F811
    from baler import haystack_api as ha

    zulu = ha.uri_to_ref(SITE["zulu"])
    r = call(two, "viewer", "GET", "/energy/shutdown?from=2026-02-02&to=2026-02-06")
    assert r.status_code == 200 and len(r.json()["sites"]) == 1 and zulu not in r.text
    assert call(two, "viewer", "GET", f"/energy/shutdown?from=2026-02-02&to=2026-02-06&sites={zulu}").status_code == 404


def test_what_a_building_does_not_measure_is_said_on_its_page_under_the_figures_and_in_print(live):
    from baler import record_edit

    app, ask, s1, s2 = live
    site = "urn:equip:haystack:site:s2"
    record_edit.apply_edit(app.store, site, {"set": {"primaryFunction": "K-12 School"}})
    record_edit.apply_edit(app.store, "urn:equip:haystack:site:s2.mtr1", {"set": {"gas": True}, "remove": []})
    try:
        g = ask("viewer", "GET", "/energy/measured", site=s2).json()
        assert g["type"] == "school" and g["missing"] == [
            "No classroom air quality (CO₂) sensors (UK Department for Education, Building Bulletin 101 (2018) sets CO₂ limits for classrooms)."]
        assert g["energy"][0] == "These energy figures are electricity only." and "Metered, but not in these figures: gas." in g["energy"]
        assert g["energy"][-1].startswith("No meter in Baler for: steam, hot water, chilled water.")
        plain = ask("viewer", "GET", "/energy/measured", site=s1).json()
        assert plain["type"] is None and plain["missing"] == [] and "no building type" in plain["checked_as"]
        said = ask("viewer", "GET", "/energy", range="2026-02").json()["not_measured"]
        assert "Metered, but not in these figures: gas at Northgate Clinic." in said
        assert "gas at Riverside Hospital; steam at any of the 2 buildings" in said[-1]
        for page in (ask("viewer", "GET", "/reports/committee", range="2026-02").text,
                     ask("viewer", "GET", "/reports/savings", site=s2, baseline=BASE, range=LATER).text):
            assert "electricity only" in page and "No classroom air quality (CO₂) sensors" in page
    finally:
        record_edit.apply_edit(app.store, site, {"remove": ["primaryFunction"]})
        record_edit.apply_edit(app.store, "urn:equip:haystack:site:s2.mtr1", {"remove": ["gas"]})


def test_what_is_not_measured_is_told_of_the_callers_sites_only(two):  # noqa: F811
    from baler import haystack_api as ha

    zulu = ha.uri_to_ref(SITE["zulu"])
    assert call(two, "viewer", "GET", f"/energy/measured?site={zulu}").status_code == 404
    assert "zulu" not in str(call(two, "viewer", "GET", "/energy?range=2026-05").json()["not_measured"]).lower()


@pytest.mark.skipif(not _playwright(), reason="needs node with the playwright package")
def test_the_savings_parts_of_the_energy_page_in_a_browser(live):
    _app, ask, _s1, _s2 = live
    ask("admin", "POST", "/energy/tariffs", {"name": "Flat", "energy_rate": 0.2, "default": True})
    env = {**os.environ, "BASE": ask.base, "PASS": "correct-horse-9", "SHOTS": os.environ.get("BALER_UI_SHOTS", "")}
    r = subprocess.run(["node", str(SCRIPT.with_name("single_ui_savings.js"))], env=env, capture_output=True, text=True, timeout=300, check=False)
    assert r.returncode == 0 and "ok all steps" in r.stdout, r.stdout + r.stderr


def test_a_return_duct_co2_sensor_is_not_a_classrooms():
    from types import SimpleNamespace as NS

    from baler.single import measured

    site = {"id": NS(id="s"), "dis": "Elm School", "primaryFunction": "K-12 School"}
    point = lambda tags: {"siteRef": NS(id="s"), **dict.fromkeys([*tags.split(), "sensor", "point"], True)}
    points = [point("zone air temp"), point("return air co2")]
    rows = {"site": [site], "meter and equip": []}
    app = NS(backend=NS(read_filter=lambda f, _n: rows.get(f, points)))
    co2 = lambda: [what for what, _why in measured.about(app)[0]["missing"]]
    assert co2() == ["classroom air quality (CO₂) sensors"]
    points.append(point("zone air co2"))
    assert co2() == []
