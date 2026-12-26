"""The Energy view's memoised summary (energy.summary): what it is keyed on.

- One role's run isn't served to another (d1a78ce; this test came after it, review of fbe78e4, LOW): whether a role's
  request runs the program at all (and is refused it, under code confinement) is that role's.
- A write to a point the program doesn't read (a calc's output, another sensor) keeps the run; a write to one it
  reads (a register) doesn't (review of fbe78e4, M7: every history write anywhere dropped it, so under live ingest
  each energy KPI's check ran the program again).
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone

import pytest

oh = pytest.importorskip("openhay")
pytest.importorskip("pyoxigraph")

from baler.single import energy, script
from baler.single import history as hist


def _rec(i, **tags):
    def val(v):
        if v is True:
            return {"_kind": "marker"}
        if isinstance(v, str) and v.startswith("@"):
            return {"_kind": "ref", "val": v[1:]}
        return v
    return {"id": {"_kind": "ref", "val": i}, "dis": i.upper(), **{k: val(v) for k, v in tags.items()}}


RECS = [_rec("m1", site=True, tz="New_York"),
        _rec("m1.m", equip=True, meter=True, elec=True, siteRef="@m1"),
        _rec("m1.kwh", point=True, his=True, kind="Number", unit="kWh", equipRef="@m1.m", siteRef="@m1",
             tz="New_York", elec=True, energy=True, sensor=True),
        _rec("m1.zat", point=True, his=True, kind="Number", unit="°F", siteRef="@m1", tz="New_York", zone=True,
             air=True, temp=True, sensor=True)]
KWH, ZAT = "urn:point:haystack/site/m1.kwh", "urn:point:haystack/site/m1.zat"


@pytest.fixture
def app(tmp_path, monkeypatch):
    from baler.haystack_import import import_records
    from baler.single.app import App

    a = App(tmp_path / "a", graph_in_memory=True)
    import_records(a.store, [oh.from_hayson(r) for r in RECS], "site")
    now = datetime.now(timezone.utc).replace(microsecond=0)
    with a.pool.connection() as conn:
        hist.write_point_values(conn, [(KWH, 1000.0 + i, now - timedelta(hours=48 - i), "kWh") for i in range(48)])
    runs = []
    monkeypatch.setattr(energy, "_summary", lambda *_a, **_k: runs.append(1) or {"sites": []})
    energy._MEMO.clear()
    a.runs = runs
    yield a
    script.STARTED_BY.set(None)
    a.close()


def _as(role):
    script.STARTED_BY.set({"role": role, "sub": f"{role}@example.com"} if role else None)


FIXED = "2026-06-01..2026-06-07"


def test_one_roles_run_is_not_served_to_another(app):
    _as("admin")
    energy.summary(app, FIXED)
    energy.summary(app, FIXED)
    assert len(app.runs) == 1  # the same role again: the run is reused
    _as("viewer")
    energy.summary(app, FIXED)
    assert len(app.runs) == 2, "an admin's run was served to a viewer"
    _as(None)
    energy.summary(app, FIXED)
    assert len(app.runs) == 3, "a request's run was served to the engine"


@pytest.mark.parametrize("rng", [FIXED, "pastWeek"])
def test_a_write_the_program_doesnt_read_keeps_the_run(app, rng):
    """`pastWeek` runs to now: its end moves on every call, and is keyed as "now" (with the site's local date)."""
    _as("viewer")
    energy.summary(app, rng)
    now = datetime.now(timezone.utc).replace(microsecond=0)
    with app.pool.connection() as conn:
        hist.write_point_values(conn, [(ZAT, 70.0, now, "°F")])
        hist.write_point_values(conn, [("urn:point:calc/7/x", 3.0, now, None)])
    energy.summary(app, rng)
    assert len(app.runs) == 1, "a write to a point the Energy view doesn't read ran it again"
    with app.pool.connection() as conn:
        hist.write_point_values(conn, [(KWH, 1049.0, now, "kWh")])
    energy.summary(app, rng)
    assert len(app.runs) == 2, "a new register reading kept the old run"


def test_ranges_ending_at_different_future_times_are_two_runs(app):
    """Only an end at now is keyed "now": two ranges from the same start to different times in the future are
    different summaries (the program's months and fixed charges run to the range's end)."""
    import time

    _as("viewer")
    t0 = time.time() - 86400 * 3
    energy.summary(app, FIXED, start=t0, end=time.time() + 86400 * 40)
    energy.summary(app, FIXED, start=t0, end=time.time() + 86400 * 70)
    assert len(app.runs) == 2, "a range to next month was served the run of a range to the month after"


def test_the_weather_station_assignment_is_in_the_key(app, monkeypatch):
    """Review 4 of c20b640: which station's outside air a site's degree days come from is handed to the program
    (WEATHER), so it is in the key: a station moved to another site is another run, whatever else the key holds."""
    from baler.haystack_import import import_records

    import_records(app.store, [oh.from_hayson(r) for r in [
        _rec("m2", site=True, tz="New_York"),
        _rec("w", equip=True, weatherStation=True, siteRef="@m1"),
        _rec("w.t", point=True, his=True, kind="Number", unit="°F", equipRef="@w", siteRef="@m1", tz="New_York",
             weather=True, air=True, temp=True, sensor=True)]], "site")
    m1, m2, wt = "urn:equip:haystack:site:m1", "urn:equip:haystack:site:m2", "urn:point:haystack~2Fsite~2Fw.t"
    _r, v1 = energy.inputs(app, "pastWeek", [m1, m2])
    assert v1.get("WEATHER") == {m1: wt}, v1.get("WEATHER")
    from baler import record_edit

    for u in ("urn:equip:haystack:site:w", "urn:point:haystack/site/w.t"):  # the station moves to m2
        record_edit.delete_record(app.store, u)
    import_records(app.store, [oh.from_hayson(r) for r in [
        _rec("w", equip=True, weatherStation=True, siteRef="@m2"),
        _rec("w.t", point=True, his=True, kind="Number", unit="°F", equipRef="@w", siteRef="@m2", tz="New_York",
             weather=True, air=True, temp=True, sensor=True)]], "site")
    _r, v2 = energy.inputs(app, "pastWeek", [m1, m2])
    assert v2.get("WEATHER") == {m2: wt}, v2.get("WEATHER")
    monkeypatch.setattr(app.store, "generation", 7, raising=False)  # whatever the records' generation says
    for v in (v1, v2):
        v["NOW"] = v1["NOW"]
    assert energy._memo_key(app, "pastWeek", dict(v1)) != energy._memo_key(app, "pastWeek", dict(v2))


def test_the_program_reads_degree_days_from_the_station_the_key_names(tmp_path):
    """The run itself takes the station from WEATHER (not only the key): a site's degree days come from its own
    station's outside air, and a site with none has none. (Merge into sn-audit: the degree-day base is the site's
    jurisdiction's, 00be65d, not guessed from an F in the unit, so the site is in the US: 65 °F.)"""
    from baler.haystack_import import import_records
    from baler.single.app import App

    a = App(tmp_path / "b", graph_in_memory=True)
    try:
        us = [_rec("m1", site=True, tz="New_York", geoCountry="US"), *RECS[1:]]  # 65 °F (weather.DD_BASES)
        import_records(a.store, [oh.from_hayson(r) for r in us + [
            _rec("m2", site=True, tz="New_York"),
            _rec("w", equip=True, weatherStation=True, siteRef="@m1"),
            _rec("w.t", point=True, his=True, kind="Number", unit="°F", equipRef="@w", siteRef="@m1",
                 tz="New_York", weather=True, air=True, temp=True, sensor=True)]], "site")
        t0 = datetime(2026, 6, 2, 4, tzinfo=timezone.utc)  # midnight in New York
        with a.pool.connection() as conn:
            hist.write_point_values(conn, [("urn:point:haystack/site/w.t", 55.0, t0 + timedelta(hours=i), "°F")
                                           for i in range(48)])
            hist.write_point_values(conn, [(KWH, 1000.0 + i, t0 + timedelta(hours=i), "kWh") for i in range(48)])
        energy._MEMO.clear()
        _as("admin")
        got = {s["site"]: s for s in energy.summary(a, FIXED)["sites"]}
        one = got["urn:equip:haystack:site:m1"]
        assert one["hdd"] == pytest.approx(20.0) and one["dd_base"] == 65.0, one  # 2 full days at 55 °F
        assert got.get("urn:equip:haystack:site:m2", {}).get("hdd") is None
    finally:
        script.STARTED_BY.set(None)
        a.close()
