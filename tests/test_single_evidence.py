"""#411: a point's year against its limits, each excursion with its notes, limited to who is asking (baler.single.evidence)."""

from __future__ import annotations

import sqlite3
from datetime import datetime, timedelta, timezone

import pytest

pytest.importorskip("openhay")
pytest.importorskip("pyoxigraph")
pytest.importorskip("requests")

from test_single_site_access import SITE, call, two  # noqa: F401 - the two-site install

RH = {s: f"urn:point:test/{s}-rh" for s in SITE}


@pytest.fixture(scope="module")
def rooms(two):  # noqa: F811
    """A year of hourly humidity in one room of each site: under the limit for 5 hours in month 2, over it for 3 in
    month 8, then a day with no readings while outside, and outside at the end of the year."""
    from baler import record_edit
    from baler.single import history

    app, t0 = two["app"], datetime(2025, 1, 1, tzinfo=timezone.utc)
    hours = 366 * 24  # past the end of the site's own year
    v = [45.0] * hours
    v[1000:1005] = [15.0, 14.0, 12.0, 15.0, 16.0]
    v[5000:5003] = [66.0] * 3
    v[7000] = 70.0
    v[8750:] = [61.0] * 34
    for s, uri in RH.items():
        record_edit.create_record(app.store, "point", uri, {"dis": f"{s} OR humidity", "tags": {
            "tz": "UTC", "humidity": True, "sensor": True, "kind": "Number", "unit": "%RH", "limitLow": 20, "limitHigh": 60,
            "limitSource": "the room's schedule"}}, SITE[s])
        with app.pool.connection() as conn:
            history.write_point_values(conn, [(uri, x, t0 + timedelta(hours=i), "%RH") for i, x in enumerate(v) if not 7000 < i < 7024])
    return two


def test_a_years_record_lists_each_excursion_with_its_notes(rooms):
    from baler import haystack_api as ha

    ref = ha.uri_to_ref(RH["alpha"])
    q = f"?point={ref}&range=2025"
    r = call(rooms, "operator", "GET", "/evidence" + q).json()
    assert r["limits"] == {"low": 20.0, "high": 60.0, "source": "the room's schedule"} and len(r["months"]) == 12
    got = [(x["side"], x["worst"], x["hours"], x["ended"]) for x in r["excursions"]]
    assert got[:2] == [("below", 12.0, 5.0, "back within the limits"), ("above", 66.0, 3.0, "back within the limits")]
    assert got[2][1:] == (70.0, 3.0, "no readings after"), "a gap is not time within the limits"
    assert got[3][0] == "above" and got[3][3] == "still outside when the period ends"
    assert r["covered_pct"] < 100 and r["hours_out"] == pytest.approx(sum(x["hours"] for x in r["excursions"]), abs=0.2)
    assert r["resolved"]["first"] == "2025-01-01" and r["resolved"]["last"] == "2025-12-31"
    # a period that begins mid-excursion says when it truly began
    part = call(rooms, "operator", "GET", f"/evidence?point={ref}&range=2025-02-11..2025-02-12").json()["excursions"]
    assert part == [] or part[0]["start"] == r["excursions"][0]["start"]

    x = r["excursions"][0]
    body = {"point": ref, "at": x["at_ms"], "cause": "humidifier <b>tripped</b>", "action": "reset and checked"}
    assert call(rooms, "viewer", "POST", "/evidence/notes", body).status_code == 403
    assert call(rooms, "operator", "POST", "/evidence/notes", {**body, "cause": " "}).status_code == 400
    assert call(rooms, "operator", "POST", "/evidence/notes", body).status_code == 200
    n = call(rooms, "operator", "GET", "/evidence" + q).json()["excursions"][0]["notes"]
    assert [(k["cause"], k["who"]) for k in n] == [(body["cause"], "operator@example.com")]
    assert call(rooms, "viewer", "GET", "/evidence" + q).json()["excursions"][0]["notes"][0]["who"] is None
    page = call(rooms, "viewer", "GET", "/evidence/report" + q)
    assert "text/html" in page.headers["Content-Type"] and "default-src 'none'" in page.headers["Content-Security-Policy"]
    for want in ("20 to 60 %RH (the room&#x27;s schedule)", "low limit 20 %RH", "high limit 60 %RH", "2025-02", "humidifier &lt;b&gt;tripped", "reset and checked", "not noted", "Reviewed by"):
        assert want in page.text, want
    assert r["site_dis"] and page.text.count(f"<td>{r['site_dis']}</td>") >= 12 + 4, "the site is on every row"
    with rooms["app"].pool.connection() as conn, pytest.raises(sqlite3.DatabaseError):
        conn.execute("DELETE FROM excursion_notes")


def test_another_sites_record_is_not_there(rooms):
    from baler import haystack_api as ha

    ref = ha.uri_to_ref(RH["zulu"])
    for who in ("viewer", "operator", "operator key"):
        for path in ("/evidence", "/evidence/report"):
            assert call(rooms, who, "GET", f"{path}?point={ref}&range=2025").status_code == 404
    for who in ("operator", "operator key"):
        assert call(rooms, who, "POST", "/evidence/notes", {"point": ref, "at": 1, "cause": "x"}).status_code == 404
    with rooms["app"].pool.connection() as conn:
        assert conn.execute("SELECT count(*) FROM excursion_notes WHERE point_uri = ?", (RH["zulu"],)).fetchone()[0] == 0
