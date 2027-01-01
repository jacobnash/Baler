"""#537: readings as CSV and everything as one zip, limited to who is asking (baler.single.exports)."""

from __future__ import annotations

import csv
import io
import json
import zipfile
from urllib.parse import quote

import pytest

pytest.importorskip("openhay")
pytest.importorskip("pyoxigraph")
pytest.importorskip("requests")

from test_single_site_access import POINT, REF, SITE, T0, call, two  # noqa: F401 - the two-site install


def _rows(text: str) -> list[dict]:
    return list(csv.DictReader(io.StringIO(text.lstrip("\ufeff"))))


def test_a_points_readings_as_csv_with_unit_and_zone_and_only_the_callers_sites(two):  # noqa: F811
    from datetime import datetime
    from zoneinfo import ZoneInfo

    day = datetime.fromtimestamp(T0 / 1000, ZoneInfo("UTC")).date()
    rng = f"&range={day.replace(day=1)}..{day}"
    r = call(two, "viewer", "GET", f"/export/readings.csv?point={quote(REF['alpha'])}{rng}")
    r.encoding = "utf-8"
    assert r.status_code == 200 and r.headers["Content-Type"].startswith("text/csv"), r.text
    rows = _rows(r.text)
    with two["app"].pool.connection() as conn:
        from baler.single import history

        n = len(history.read_arrays(conn, POINT["alpha"])[0])
    assert len(rows) == n >= 30 and float(rows[0]["Value"]) == 70.0
    zone = ZoneInfo(rows[0]["Time zone"])
    first = datetime.fromisoformat(rows[0]["Time (site's clock)"])
    assert first.timestamp() * 1000 == T0 and first.utcoffset() == first.astimezone(zone).utcoffset()
    # another site's point reads as missing, alone or beside one of theirs; and none is a 400
    for who in ("viewer", "operator", "operator key"):
        for q in (f"point={quote(REF['zulu'])}", f"point={quote(REF['alpha'])}&point={quote(REF['zulu'])}"):
            got = call(two, who, "GET", f"/export/readings.csv?{q}{rng}")
            assert got.status_code == 404 and "70.0" not in got.text, got.text
    assert call(two, "viewer", "GET", "/export/readings.csv").status_code == 400


def test_a_text_a_spreadsheet_would_run_is_only_text():
    from baler.single import exports

    assert [exports.text(x) for x in ("=1+1", "@x", "-5 room", "Room 5", None)] == ["'=1+1", "'@x", "'-5 room", "Room 5", ""]


def test_an_admin_takes_one_site_or_everything_and_nobody_else_does(two):  # noqa: F811
    for who in ("viewer", "operator", "wide", "operator key"):
        assert call(two, who, "GET", "/export/all.zip").status_code == 403
    r = call(two, "admin", "GET", "/export/all.zip")
    z = zipfile.ZipFile(io.BytesIO(r.content))
    assert z.testzip() is None
    names = z.namelist()
    assert {"README.txt", "model/model.json", "model/points.csv", "calendar.csv", "findings.csv", "finding_history.csv", "shift_notes.csv", "excursion_notes.csv",
            "tariffs.json", "rules.json", "calculations.json", "dashboards.json", "settings.json"} <= set(names)
    points = {p["Id"]: p for p in _rows(z.read("model/points.csv").decode())}
    assert "point" in points[REF["alpha"].lstrip("@")]["Tags"].split()
    readings = [n for n in names if n.startswith("readings/")]
    assert sum(len(_rows(z.read(n).decode())) for n in readings) >= 60
    assert {x["name"] for x in json.loads(z.read("rules.json"))} == {"too warm"}
    assert len(_rows(z.read("findings.csv").decode())) >= 2 and "alpha note" in z.read("shift_notes.csv").decode()
    readme = z.read("README.txt").decode()
    assert "Not included:" in readme and "passwords" in readme
    everything = b"".join(z.read(n) for n in names)
    assert b"password_hash" not in everything and b"jwt" not in everything.lower()
    # one site: nothing of the other's, and the shared parts are listed as left out
    r = call(two, "admin", "GET", f"/export/all.zip?site={quote(SITE['alpha'])}")
    z = zipfile.ZipFile(io.BytesIO(r.content))
    assert not [n for n in z.namelist() if b"zulu" in z.read(n).lower() or "zulu" in n.lower()]
    assert "rules.json" not in z.namelist() and "rules, calculations" in z.read("README.txt").decode()
    assert call(two, "admin", "GET", "/export/all.zip?site=nowhere").status_code == 404


def test_one_sites_export_holds_the_default_tariff_it_is_priced_at(two):  # noqa: F811
    """#628: a site with no tariff assigned is priced at the default, and its export left that tariff out."""
    from baler.single import energy

    app = two["app"]
    with app.pool.connection() as conn:
        (had,) = conn.execute("SELECT tariff_id FROM site_tariffs WHERE site_ref = ?", (SITE["alpha"],)).fetchone()
    house = energy.save_tariff(app, {"name": "House rate", "energy_rate": 0.2, "default": True})["id"]
    energy.assign(app, SITE["alpha"], None)
    try:
        z = zipfile.ZipFile(io.BytesIO(call(two, "admin", "GET", f"/export/all.zip?site={quote(SITE['alpha'])}").content))
        assert [t["name"] for t in json.loads(z.read("tariffs.json"))] == ["House rate"]
        z = zipfile.ZipFile(io.BytesIO(call(two, "admin", "GET", f"/export/all.zip?site={quote(SITE['zulu'])}").content))
        assert [t["name"] for t in json.loads(z.read("tariffs.json"))] == ["Zulu rate card"]  # its own, not the default
    finally:
        energy.assign(app, SITE["alpha"], had)
        with app.pool.connection() as conn:
            conn.execute("DELETE FROM tariffs WHERE id = ?", (house,))
    assert [c["target"] for c in two["app"].accounts.changes() if c["event"] == "data exported"][-1] == "every site"


def test_an_excursion_note_on_a_deleted_point_is_said_to_be_left_out(two):  # noqa: F811
    """#628: notes on a point deleted since were left out of the export without a word. (Notes are append-only: this
    one stays in the module's install, so this test is the file's last.)"""
    app = two["app"]
    with app.pool.connection() as conn:
        conn.execute("INSERT INTO excursion_notes (point_uri, at_ms, cause, action, who, noted_at) VALUES "
                     "('urn:point:gone/ahu/sat', 0, 'door open', NULL, 'admin', 0)")
    for q in ("", f"?site={quote(SITE['alpha'])}"):
        z = zipfile.ZipFile(io.BytesIO(call(two, "admin", "GET", "/export/all.zip" + q).content))
        assert "- 1 excursion note on points deleted since" in z.read("README.txt").decode(), q
        assert "door open" not in z.read("excursion_notes.csv").decode()
