"""#562: one page for people who don't run the building, limited to who is asking (baler.single.committee)."""

from __future__ import annotations

import json
import subprocess
import time
from datetime import datetime, timedelta, timezone

import pytest

oh = pytest.importorskip("openhay")
pytest.importorskip("pyoxigraph")
pytest.importorskip("pandas")

import synthetic_dataset as dataset
from test_single_site_access import call, two  # noqa: F401 - the two-site install
from test_single_ui_browser import _playwright


@pytest.fixture(scope="module")
def thirty(tmp_path_factory):
    """Thirty buildings, a day's use each hour of June 2025 and June 2026: every one a tenth lower in 2026 but the
    last, whose 2025 has only ten days."""
    from baler.haystack_import import import_records
    from baler.single import access, energy, history
    from baler.single.app import App

    app = App(tmp_path_factory.mktemp("committee"), graph_in_memory=True)
    one = [r for r in dataset.records(dataset.SMALL) if r["id"]["val"].split(".")[:2] in (["s1"], ["s1", "mtr1"])]
    assert len(one) >= 3, one
    recs = []
    for i in range(30):
        text = json.dumps(one).replace("s1", f"b{i:02d}").replace("Riverside Hospital", f"Building {i:02d}")
        recs += [oh.from_hayson(r) for r in json.loads(text)]
    import_records(app.store, recs, "site")
    rows = []
    for i in range(30):
        for year, kw in ((2025, 100.0 + i), (2026, (100.0 + i) * 0.9)):
            t0 = datetime(year, 6, 1, tzinfo=timezone.utc) + timedelta(days=20 if i == 29 and year == 2025 else 0)
            rows += [(f"urn:point:haystack/site/b{i:02d}.mtr1.kw", kw, t0 + timedelta(hours=h), "kW")
                     for h in range(int((datetime(year, 7, 2, tzinfo=timezone.utc) - t0).total_seconds() // 3600))]
    site = next(s["uri"] for s in access.all_sites(app) if s["dis"] == "Building 00")
    with app.pool.connection() as conn:
        history.write_point_values(conn, rows)
        now, june = time.time(), datetime(2026, 6, 15, 12, tzinfo=timezone.utc).timestamp()
        for n, (cls, state, annual) in enumerate((("energy", "verified", 1200), ("comfort", "fixed", None), ("safety", "new", None), ("energy", "assigned", 800))):
            conn.execute("INSERT INTO findings (site, number, kind, subject, title, class, state, measure, first_seen, last_seen, fixed_at, created_at, updated_at) "
                         "VALUES (?, ?, 'manual', ?, 'VAV-2-03 zoneTempSensor stuck', ?, ?, ?, ?, ?, ?, ?, ?)",
                         (site, n + 1, f"s{n}", cls, state, json.dumps({"annual_cost": annual}) if annual else None, june, june, june if state in ("verified", "fixed") else None, now, now))
    energy.save_tariff(app, {"name": "Flat", "energy_rate": 0.1, "currency": "USD", "default": True})
    yield app
    app.close()


def test_thirty_buildings_on_one_page_in_plain_words(thirty, tmp_path):
    from baler.single import committee

    d = committee.data(thirty, "2026-06", None)
    assert len(d["rows"]) == 30 and (d["first"], d["last"]) == ("2026-06-01", "2026-06-30")
    assert d["compared"] == 29 and d["change_pct"] == pytest.approx(-10, abs=0.2)
    page = committee.render(d)
    by = {r["dis"]: r for r in d["rows"]}
    assert by["Building 29"]["day"] is None and by["Building 00"]["kwh"] == pytest.approx(90 * 720, rel=0.01)
    assert "10 % less" in page and "not comparable" in page and "29 of 30 buildings" in page
    assert "Fixed in the period: 1 energy waste, 1 comfort. Still open: 1 safety, 1 energy waste." in page
    assert "<b>Estimated</b>, not measured: 1,200 USD a year" in page and "800 USD" in page and "No budget is recorded" in page
    for word in ("zoneTemp", "VAV", "mtr1", "MTR1", "urn:", "kW<"):
        assert word not in page, word
    assert "no figure entered" not in page
    if _playwright():
        f, pdf = tmp_path / "page.html", tmp_path / "page.pdf"
        f.write_text(page)
        js = ("const {chromium}=require('playwright');(async()=>{const b=await chromium.launch();const p=await b.newPage();"
              "await p.goto('file://'+process.argv[1]);await p.pdf({path:process.argv[2],preferCSSPageSize:true});await b.close()})()")
        subprocess.run(["node", "-e", js, str(f), str(pdf)], check=True, timeout=120)
        import re

        assert len(re.findall(rb"/Type\s*/Page\b(?!s)", pdf.read_bytes())) == 1, "thirty buildings fit one page"


def test_a_page_is_about_the_callers_sites_only(two):  # noqa: F811
    from test_single_site_access import REF, SITE

    from baler import haystack_api as ha

    r = call(two, "viewer", "GET", "/reports/committee?range=2026-05")
    assert r.status_code == 200 and r.headers["Content-Type"].startswith("text/html"), r.text
    assert "1 building " in r.text and "zulu" not in r.text.lower() and REF["zulu"] not in r.text
    assert call(two, "viewer", "GET", f"/reports/committee?range=2026-05&sites={ha.uri_to_ref(SITE['zulu'])}").status_code == 404


def test_an_unknown_site_is_refused_not_a_page_about_no_buildings(two):  # noqa: F811
    """#628: it answered 200 with no buildings for every role."""
    for who in ("admin", "wide", "viewer"):
        r = call(two, who, "GET", "/reports/committee?range=2026-05&sites=nosuchsite")
        assert r.status_code == 404 and "no such site" in r.text, (who, r.status_code)
    from test_single_site_access import SITE

    from baler import haystack_api as ha

    assert call(two, "admin", "GET", f"/reports/committee?range=2026-05&sites={ha.uri_to_ref(SITE['zulu'])}").status_code == 200
