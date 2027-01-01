"""QA B11: the demo gets an office (Chicago, USD) and a school (Toronto, CAD) beside the hospital
(New York, USD), each with its own zone, tariff, area unit and planted faults; and a portfolio cost
in two currencies is never added into one figure.

That the planted faults are found, in their windows, with nothing else firing on clean equipment,
is checked over the demo year in test_single_demo.py (the same test as the hospital's)."""

from __future__ import annotations

import os
import subprocess
import threading
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

pytest.importorskip("openhay")
pytest.importorskip("pyoxigraph")
pytest.importorskip("pandas")

END = datetime.now(timezone.utc).replace(minute=0, second=0, microsecond=0)  # recent, so the page's pastWeek has it
START = END - timedelta(days=14)
RANGE = f"{(START + timedelta(days=2)).date()}..{(END - timedelta(days=2)).date()}"


@pytest.fixture(scope="module")
def app(tmp_path_factory):
    from baler.single import demo
    from baler.single.app import App

    a = App(str(tmp_path_factory.mktemp("sites")))
    a.info = demo.build(a, START, END, fast=False)
    a.ids = {r["dis"]: r["id"].id for r in a.backend.read_filter("site", None)}
    yield a
    a.close()


def test_three_sites_in_three_zones_with_their_own_tariffs_and_units(app):
    from baler.single import energy, ranges

    assert set(app.ids) == {"Demo Hospital", "Demo Office", "Demo School"}
    r = ranges.resolve_sites(app, RANGE)
    assert r["zones"] == ["America/Chicago", "America/New_York", "America/Toronto"] and r["tz"] is None
    by = {t["name"]: t for t in energy.tariffs(app)}
    assert by["School (Toronto)"]["currency"] == "CAD" and by["Office (Chicago)"]["demand_interval_min"] == 30
    assert by["School (Toronto)"]["sites"] == [app.ids["Demo School"]]
    planted = {(p["rule"], p["equip"]) for p in app.info["planted"]}
    assert {("rtu_fan_24h", "d2.rtu2"), ("ahu_heat_cool", "d3.ahu1"), ("ahu_heat_cool", "d1.ahu2")} <= planted


def test_a_portfolio_never_adds_usd_and_cad(app):
    from baler.single import energy

    e = energy.summary(app, RANGE)
    rows = {r["dis"]: r for r in e["sites"]}
    assert rows["Demo School"]["currency"] == "CAD" and rows["Demo Office"]["currency"] == "USD"
    t = e["totals"]
    assert t["cost"] is None and t["currency"] == "mixed", t  # not the sum of the two
    assert set(t["cost_by_currency"]) == {"CAD", "USD"}
    usd = sum(r["cost"] for r in e["sites"] if r["currency"] == "USD" and r["cost"] is not None)
    assert t["cost_by_currency"]["USD"]["cost"] == pytest.approx(usd, abs=0.01)
    assert t["cost_by_currency"]["CAD"]["cost"] == pytest.approx(rows["Demo School"]["cost"], abs=0.01)
    assert "USD" in t["currency_note"] and "CAD" in t["currency_note"]
    # ft² and m² don't add into one area either
    assert rows["Demo School"]["kwh_per_area_unit"] == "kWh/m²" and rows["Demo Office"]["kwh_per_area_unit"] == "kWh/ft²"
    assert t["kwh_per_area"] is None and "different units" in t["area_note"]
    assert t["kwh"] == pytest.approx(sum(r["kwh"] for r in e["sites"]), abs=0.5)  # kWh is kWh: it adds


def test_fault_cost_totals_by_currency(app):
    from baler.single import faults

    with app.pool.connection() as conn:
        conn.execute("INSERT INTO rules (id, name, filter, code, severity, enabled, created_at, cost_per_hour, form, "
                     "lookback_min) VALUES ('fx', 'Costed by hand', 'point', 'False', 'warning', 1, ?, 2.0, 'window', 60)",
                     (time.time(),))
        t0 = (START + timedelta(days=4)).timestamp()
        for point in ("d1.ahu1.dat", "d3.ahu1.dat"):
            conn.execute("INSERT INTO alarms (rule_id, point_uri, message, severity, opened_at, cleared_at) "
                         "VALUES ('fx', ?, 'x', 'warning', ?, ?)", (f"urn:point:haystack/demo/{point}", t0, t0 + 5 * 3600))
    try:
        f = faults.history(app, RANGE)
        mine = [r for r in f["rows"] if r["rule_id"] == "fx"]
        # d1 (demo.py's site) has no tariff: its currency is unknown, never assumed USD (rule-engine audit)
        assert sorted(str(r["currency"]) for r in mine) == ["CAD", "None"] and all(r["cost"] == 10.0 for r in mine)
        assert f["totals"]["cost"] is None and f["totals"]["cost_by_currency"]["CAD"] == 10.0
        by_rule = next(r for r in f["by_rule"] if r["rule_id"] == "fx")
        assert by_rule["cost"] is None and by_rule["cost_by_currency"] == {"CAD": 10.0, "unknown": 10.0}
    finally:
        with app.pool.connection() as conn:
            conn.execute("DELETE FROM alarms WHERE rule_id = 'fx'")
            conn.execute("DELETE FROM rules WHERE id = 'fx'")


def test_the_report_lists_each_currency(app):
    from baler.single import dashboards

    d = {"id": "p", "name": "Portfolio", "range": RANGE, "scope": {}, "tiles": [{"type": "energy", "title": "Energy"}]}
    text = dashboards.render_text(dashboards.view(app, d))
    # the portfolio's line, not a site's ("Demo Office: ..."); its "(cost includes ...)" note (#477) may hold a colon
    line = next(x for x in text.splitlines() if "kWh, cost" in x and x.startswith("  ") and ":" not in x.split(" (")[0])
    assert " CAD; " in line or line.rstrip().endswith(" USD") and " CAD" in line, line


def test_the_feed_brings_every_site_up_to_now(app):
    from baler.single import demo

    def last(prefix):
        with app.pool.connection() as conn:
            return conn.execute("SELECT MAX(last_ts) FROM points WHERE uri LIKE ?",
                                (f"urn:point:haystack/demo/{prefix}.%",)).fetchone()[0]
    assert demo.feed(app, END + timedelta(hours=2)) > 0
    for s in ("d1", "d2", "d3"):
        assert last(s) >= (END + timedelta(hours=1, minutes=45)).timestamp() * 1000, s


def test_the_portfolio_in_a_browser(app):
    """tests/e2e/single_ui_demo_sites.js: the Energy page over the three sites lists each currency's cost
    and says they aren't added; the per-area column carries each site's unit."""
    from baler.single.app import make_server

    if subprocess.run(["node", "-e", "require('playwright')"], capture_output=True, check=False).returncode:
        pytest.skip("Playwright isn't available to node")
    app.accounts.create_user("admin@example.com", "demo-sites-pass-1", "admin")
    srv = make_server(app, "127.0.0.1", 0)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    try:
        script = Path(__file__).resolve().parent / "e2e" / "single_ui_demo_sites.js"
        r = subprocess.run(["node", str(script)], env={**os.environ, "BASE": f"http://127.0.0.1:{srv.server_address[1]}",
                                                       "PASS": "demo-sites-pass-1",
                                                       "SHOTS": os.environ.get("BALER_UI_SHOTS", "")},
                           capture_output=True, text=True, timeout=180, check=False)
        assert r.returncode == 0, r.stdout + r.stderr
        assert sum(line.startswith("ok ") for line in r.stdout.splitlines()) == 10, r.stdout
    finally:
        srv.shutdown()


def test_the_schools_breaks_are_in_its_calendar_once(app):
    """QA portfolio audit 2: the school's simulated breaks are in its site calendar (inclusive dates), and
    building again doesn't add them twice nor touch an admin's own entries."""
    from baler.single import demo_sites, site_calendar

    got = [(e["from"], e["to"], e["kind"], e["label"]) for e in site_calendar.entries(app, app.ids["Demo School"])]
    assert got == [("2026-01-01", "2026-01-04", "closed", "winter break"), ("2026-03-16", "2026-03-22", "closed", "March break"),
                   ("2026-06-26", "2026-09-07", "closed", "summer"), ("2026-12-19", "2027-01-03", "closed", "winter break")]
    assert demo_sites.calendar(app) == 0
    assert site_calendar.entries(app, app.ids["Demo Hospital"]) == []
