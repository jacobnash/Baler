"""QA B5 (sites in different zones) and B6 (partial days).

Two sites: Riverside Hospital in New York and Northgate Clinic, moved here to
Los Angeles. A site's "yesterday" is its own local day, so a portfolio reads
each site over its own days and adds the results; it never cuts one site's
days at another's midnight.

The data, worked by hand. A and B are the days three and two days ago (New York):
- Riverside (New York) reads 100 kW from 05:00 on day A: day A is partial
  (19 of 24 hours, 1,900 kWh), day B whole (2,400 kWh).
- Northgate (Los Angeles) reads 50 kW on days A and B of its own calendar, and
  1,000 kW on the days either side. Read over New York's days, its range would
  start at 21:00 the day before A, Los Angeles time, and take in three hours at
  1,000 kW: 2,400 + 3,000 - 150 = 5,250 kWh instead of 2,400.
- A fault on a Northgate point opens at 22:00 on day B (Los Angeles) and clears
  at 02:00 the day after: two hours of it fall in Northgate's range. New York's
  range ended before it opened.
- A KPI point per site, kept in UTC as derived points are ("Daily hours"), holds one value a day stamped at
  the site's own local midnight: 24 on days A and B, 1,000 on the days either side. Summed over the range it
  gives each site's hours in its own range, 48 each; a day of the other site's calendar would bring in 1,000.
- "Hours", the same points read every hour, are no daily figures: a KPI tile shows none and says why (#412).
"""

from __future__ import annotations

import json
import os
import subprocess
import threading
from datetime import datetime, time, timedelta, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

import pytest

oh = pytest.importorskip("openhay")
pytest.importorskip("pyoxigraph")
pytest.importorskip("pandas")

import synthetic_dataset as dataset

NY, LA, UTC = ZoneInfo("America/New_York"), ZoneInfo("America/Los_Angeles"), timezone.utc
TODAY = datetime.now(NY).date()
A, B = TODAY - timedelta(days=3), TODAY - timedelta(days=2)
RANGE = f"{A}..{B}"
P = "urn:point:haystack/site/"


def _at(day, zone, hour=0):
    return datetime.combine(day, time(hour), zone)


def _every(t0, t1, step, value):
    t = t0.astimezone(UTC)
    while t < t1.astimezone(UTC):
        yield t, value(t)
        t += step


@pytest.fixture(scope="module")
def app(tmp_path_factory):
    from baler.haystack_import import import_records
    from baler.single import history as hist
    from baler.single.app import App

    a = App(tmp_path_factory.mktemp("zones"), graph_in_memory=True)
    recs = []
    for r in json.loads(json.dumps(dataset.records(dataset.SMALL))):
        rid = str(r.get("id", {}).get("val", ""))
        if rid.endswith(".mtr1.kwh"):
            continue  # kW only: the sums below are kW integrated
        if (rid == "s2" or rid.startswith("s2.")) and "tz" in r:
            r["tz"] = "Los_Angeles"
        recs.append(r)
    for s in ("s1", "s2"):  # a KPI per site, in UTC like a derived point
        for pid, dis in (("hours", "Hours"), ("dhours", "Daily hours")):
            recs.append({"id": {"_kind": "ref", "val": f"{s}.{pid}"}, "dis": dis, "point": {"_kind": "marker"},
                         "his": {"_kind": "marker"}, "kpi": {"_kind": "marker"}, "kind": "Number", "tz": "UTC",
                         "unit": "h", "siteRef": {"_kind": "ref", "val": s}})
    import_records(a.store, [oh.from_hayson(r) for r in recs], "site")
    ids = {str(r.get("dis")): r["id"].id for r in a.backend.read_filter("site", None)}
    a.ny, a.la = ids["Riverside Hospital"], ids["Northgate Clinic"]
    now = datetime.now(UTC)
    q = timedelta(minutes=15)
    la_low = (_at(A, LA), _at(B + timedelta(days=1), LA))
    # each reading is stamped at the end of the 15 minutes it covers: New York's from 05:00 is first stamped 05:15
    rows = [(P + "s1.mtr1.kw", v, t, "kW") for t, v in _every(_at(A, NY, 5) + q, now, q, lambda t: 100.0)]
    rows += [(P + "s2.mtr1.kw", v, t, "kW") for t, v in _every(
        _at(A - timedelta(days=1), LA), now, q, lambda t: 50.0 if la_low[0] < t <= la_low[1] else 1000.0)]
    for s, zone in (("s1", NY), ("s2", LA)):
        rows += [(P + f"{s}.hours", 1.0, t, "h") for t, _ in _every(
            _at(A - timedelta(days=2), UTC), _at(B + timedelta(days=2), UTC), timedelta(hours=1), lambda t: 1.0)]
        # one value a day at the site's own midnight (a KPI is one value per site per day, #412)
        rows += [(P + f"{s}.dhours", 24.0 if d in (A, B) else 1000.0, _at(d, zone).astimezone(UTC), "h")
                 for d in (A - timedelta(days=d) for d in range(-3, 3))]
    with a.pool.connection() as conn:
        hist.write_point_values(conn, rows)
        fault_point = P + "s2.ahu1.dat"
        conn.execute("INSERT INTO alarms (rule_id, point_uri, message, severity, opened_at, cleared_at) "
                     "VALUES ('z1', ?, 'Late fault', 'warning', ?, ?)",
                     (fault_point, _at(B, LA, 22).timestamp(), _at(B + timedelta(days=1), LA, 2).timestamp()))
    yield a
    a.close()


def test_each_site_is_read_over_its_own_local_days(app):
    from baler.single import ranges

    r = ranges.resolve_sites(app, RANGE, [app.ny, app.la])
    assert r["tz"] is None and r["zones"] == ["America/Los_Angeles", "America/New_York"]
    assert r["dates"] == f"{A}..{B}"
    assert r["sites"][app.ny]["start"] == _at(A, NY).timestamp()
    assert r["sites"][app.la]["start"] == _at(A, LA).timestamp()  # three hours later than New York's
    assert (r["start"], r["end"]) == (_at(A, NY).timestamp(), _at(B + timedelta(days=1), LA).timestamp())
    one = ranges.resolve_sites(app, RANGE, [app.la])
    assert one["tz"] == "America/Los_Angeles"


def test_energy_adds_each_sites_own_days(app):
    from baler.single import energy

    e = energy.summary(app, RANGE, [app.ny, app.la])
    by = {r["dis"]: r for r in e["sites"]}
    la, ny = by["Northgate Clinic"], by["Riverside Hospital"]
    assert la["kwh"] == 2400.0, la["daily"]  # 50 kW x 48 h; New York's days would give 5,250
    assert la["daily"] == {str(A): 1200.0, str(B): 1200.0} and la["partial_days"] == {}
    assert ny["kwh"] == 4300.0  # 19 h + 24 h at 100 kW
    assert e["totals"]["kwh"] == 6700.0
    assert e["resolved"]["tz"] is None


def test_a_partial_day_is_marked_and_left_out_of_the_daily_mean(app):
    """QA B6: the year's daily KPI averaged a five-hour first day as a whole day."""
    from baler.single import energy

    ny = energy.summary(app, RANGE, [app.ny])["sites"][0]
    assert ny["daily"] == {str(A): 1900.0, str(B): 2400.0}
    assert ny["partial_days"] == {str(A): {"hours": 19.0, "of": 24}}
    assert ny["daily_mean"] == 2400.0 and ny["whole_days"] == 1  # not (1,900 + 2,400) / 2


def test_a_script_gets_the_energy_pages_figures_and_whole_days(app):
    """The KPI disagreed with the Energy page on the first day (1,192.7 against 955.5): a script now asks
    for the page's own figures, and energy_daily() gives whole days only."""
    code = (f"d = energy_daily('{app.ny}', '{RANGE}')\n"
            f"e = energy('{RANGE}', ['{app.ny}'])[0]\n"
            "[[str(k.date()), float(v), str(k.tz)] for k, v in d.items()], e['kwh'], sorted(e['partial_days'])")
    res = app.console.run(code, None)
    assert res.get("ok"), res
    days, kwh, partial = res["value"]
    assert days == [[str(B), 2400.0, "America/New_York"]]  # the partial first day is left out
    assert kwh == 4300.0 and partial == [str(A)]


def test_fault_hours_are_cut_at_each_sites_own_midnight(app):
    from baler.single import faults

    f = faults.history(app, RANGE, [app.ny, app.la])
    late = [r for r in f["rows"] if r["rule_id"] == "z1"]
    assert len(late) == 1 and late[0]["hours"] == 2.0, late  # 22:00 to midnight, Los Angeles
    assert f["resolved"]["tz"] is None


def test_a_dashboard_tile_cuts_each_point_at_its_own_sites_range(app):
    from baler.single import dashboards, kpi_rollup, kpis

    d = {"id": "z", "name": "Two zones", "range": RANGE, "scope": {},
         "tiles": [{"type": "kpi", "title": "Hours", "name": "Daily hours", "fold": "sum"},
                   {"type": "kpi", "title": "Hourly", "name": "Hours", "fold": "sum"}]}
    v = dashboards.view(app, d, sites=[app.ny, app.la])
    k = v["tiles"][0]["data"]
    # each site's own days A and B, never a day of the other's calendar (1,000 there)
    assert {r["dis"]: r["value"] for r in k["rows"]} == {"Riverside Hospital": 48.0, "Northgate Clinic": 48.0}, k
    assert k["total"] == 96.0
    page = kpis.kpi(app, "Daily hours", RANGE, [app.ny, app.la])
    assert {r["dis"]: (r["value"], r["days_counted"]) for r in page["sites"]} == {
        "Riverside Hospital": (48.0, 2), "Northgate Clinic": (48.0, 2)}, page["sites"]
    text = dashboards.render_text(v)
    assert f"{RANGE} ({A} to {B}, each site's local days: America/Los_Angeles, America/New_York)" in text
    # values every hour are no day's figure: no figure, and the reason (#412); each site's two midnights in the
    # range are its own (New York's and Los Angeles's), so 46 of its 48 are said
    h = v["tiles"][1]["data"]
    assert {r["dis"]: r["value"] for r in h["rows"]} == {"Riverside Hospital": None, "Northgate Clinic": None}, h
    assert h["total"] is None and all(r["data_says"] == kpi_rollup.off_day(46) for r in h["rows"]), h["rows"]


def test_the_energy_page_says_each_sites_days_and_marks_the_partial_day(app):
    """tests/e2e/single_ui_zones.js: pastWeek over both sites says it reads each site's local days, and
    names Riverside's partial first day with its hours, drawn apart and left out of the daily mean."""
    from baler.single.app import make_server

    if subprocess.run(["node", "-e", "require('playwright')"], capture_output=True, check=False).returncode:
        pytest.skip("Playwright isn't available to node")
    pw = "zones-setup-pass-1"
    app.accounts.create_user("admin@example.com", pw, "admin")
    srv = make_server(app, "127.0.0.1", 0)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    try:
        script = Path(__file__).resolve().parent / "e2e" / "single_ui_zones.js"
        r = subprocess.run(["node", str(script)], env={**os.environ, "BASE": f"http://127.0.0.1:{srv.server_address[1]}",
                                                       "PASS": pw, "DAY": str(A),
                                                       "SHOTS": os.environ.get("BALER_UI_SHOTS", "")},
                           capture_output=True, text=True, timeout=180, check=False)
        assert r.returncode == 0, r.stdout + r.stderr
        assert sum(line.startswith("ok ") for line in r.stdout.splitlines()) == 4, r.stdout
    finally:
        srv.shutdown()


def test_a_day_not_over_at_the_site_is_partial_even_in_its_last_hour(tmp_path, monkeypatch):
    """At 23:50 in New York (04:50 UTC the next day) the day had every hourly bin filled, so it counted as whole
    and its 23 h 50 min dragged the daily mean down (the Energy page said 2,383.3 kWh for 2,400 whole days). A
    day that hasn't ended at the site is partial, with the hours so far."""
    from baler.haystack_import import import_records
    from baler.single import energy
    from baler.single import history as hist
    from baler.single.app import App

    a = App(tmp_path / "d", graph_in_memory=True)
    try:
        recs = [r for r in json.loads(json.dumps(dataset.records(dataset.SMALL)))
                if not str(r.get("id", {}).get("val", "")).endswith(".mtr1.kwh")]
        import_records(a.store, [oh.from_hayson(r) for r in recs], "site")
        ny = next(r["id"].id for r in a.backend.read_filter("site", None) if str(r.get("dis")) == "Riverside Hospital")
        day = datetime(2026, 12, 10).date()
        now = _at(day, NY, 23) + timedelta(minutes=50)
        q = timedelta(minutes=15)
        with a.pool.connection() as conn:
            hist.write_point_values(conn, [(P + "s1.mtr1.kw", 100.0, t, "kW") for t, _ in _every(
                _at(day - timedelta(days=1), NY) + q, now, q, lambda t: 0)])
        monkeypatch.setattr(energy, "_now", lambda: now.timestamp(), raising=False)
        row = next(s for s in energy.summary(a, sites=[ny], start=_at(day - timedelta(days=1), NY).timestamp(),
                                             end=_at(day + timedelta(days=1), NY).timestamp())["sites"])
        assert str(day) in row["partial_days"], row["partial_days"]
        assert 23.8 <= row["partial_days"][str(day)]["hours"] < 24
        assert row["daily_mean"] == 2400.0 and row["whole_days"] == 1
    finally:
        a.close()


# ------------------------------------------------------------------ #607: one rule for whose clock, and whose name

def test_zones_are_compared_by_their_rules_not_their_names():
    from baler.single import ranges

    assert ranges.shared(["US/Eastern", "America/New_York"]) == "America/New_York"
    assert ranges.shared(["Asia/Calcutta", "Asia/Kolkata"]) and ranges.shared(["UTC"]) == "UTC"
    for apart in (["America/New_York", "America/Chicago"], ["America/Denver", "America/Phoenix"],
                  ["America/New_York", "America/Havana"], ["America/New_York", None], []):  # Havana changes at another hour
        assert ranges.shared(apart) is None, apart


def test_two_sites_under_two_names_of_one_zone_share_it():
    from types import SimpleNamespace

    from baler import haystack_api as ha
    from baler.single import dashboards, ranges

    recs = [{"id": oh.Ref(f"s{i}"), "site": oh.MARKER, "tz": tz} for i, tz in enumerate(("US/Eastern", "New_York"))]
    by = {r["id"].id: r for r in recs}
    app = SimpleNamespace(backend=SimpleNamespace(read_filter=lambda *a: recs, read_ids=lambda ids: [by.get(i.id) for i in ids]))
    assert ranges.zone_of(app) == "America/New_York"
    r = ranges.resolve_sites(app, "yesterday")
    assert r["tz"] == "America/New_York" and "per_site" not in r
    assert dashboards._report_tz({"resolved": r}) == "America/New_York"
    recs[1]["tz"] = "Chicago"
    assert ranges.zone_of(app) == ha._iana(ha.DEFAULT_TZ) and ranges.resolve_sites(app, "yesterday")["tz"] is None


def test_a_point_tagged_with_another_zone_is_drawn_on_its_sites_clock(app):
    """The KPI points carry tz UTC, as a derived point can; their dashboard chart and report are the site's."""
    from baler.single import dashboards, ranges

    d = {"id": "z", "name": "One zone", "range": RANGE, "scope": {}, "tiles": [
        {"type": "chart", "title": "Hours", "filter": 'point and dis=="Hours"', "interval": "1h", "by": "point"},
        {"type": "alarms", "title": "Alarms"}]}
    v = dashboards.view(app, d, sites=[app.ny])
    c = v["tiles"][0]["data"]
    assert c["tz"] == "America/New_York" and c["ts"]
    page = dashboards.render_html(v)
    first = datetime.fromisoformat(c["ts"][0]).astimezone(NY)
    assert first.hour == 0 and f"{first:%Y-%m-%d %H:%M} {first.tzname()}</text>" in page  # the chart's end, zone named
    made = datetime.fromisoformat(v["generated_at"]).astimezone(NY)
    said = f"generated {made:%Y-%m-%d %H:%M} {made.tzname()}"
    assert said in page and said in dashboards.render_text(v)
    rec = next(r for r in app.backend.read_filter('dis=="Hours"', None) if r["siteRef"].id == app.la)
    assert rec["tz"] == "UTC" and ranges.record_zone(app, rec) == "America/Los_Angeles"


def test_a_console_result_says_the_zone_its_times_are_in(app):
    res = app.console.run("pd.DataFrame({'x': [1.0]}, index=pd.DatetimeIndex(['2026-07-01 12:00']).tz_localize('America/Los_Angeles'))", None)
    assert res["ok"] and res["chartable"] and res["tz"] == "America/Los_Angeles", res
