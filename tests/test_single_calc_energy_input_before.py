"""An energy-input calc reads each register from its own reading before the span (review of fbe78e4, H2).

The Energy program in a calc job (eui, kwh_per_cdd) read its registers from an hour before the span. A register read
less often than hourly then lost the rise into the span's first reading: worked out piece by piece (a pass after each
batch of readings) a day came out lower than worked out at once. Now each register is read from its own last
reading before the span start (energy.inputs' BEFORE), however far back.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

import pytest

oh = pytest.importorskip("openhay")
pytest.importorskip("pyoxigraph")
pytest.importorskip("pandas")

from baler.single import calc_engine, calc_library, calcs
from baler.single import history as hist

Z = ZoneInfo("America/New_York")
D0 = datetime(2026, 6, 1, tzinfo=Z)
DAYS = 5
NOW = D0 + timedelta(days=DAYS, hours=1)
PT = "urn:point:haystack/site/m1.kwh"


def _rec(i, **tags):
    return {"id": {"_kind": "ref", "val": i}, "dis": i.upper(),
            **{k: ({"_kind": "marker"} if v is True else {"_kind": "ref", "val": v[1:]}
                   if isinstance(v, str) and v.startswith("@") else v) for k, v in tags.items()}}


def _app(path, tz="New_York", tagged="New_York"):
    from baler.haystack_import import import_records
    from baler.single.app import App

    app = App(path, graph_in_memory=True)
    import_records(app.store, [oh.from_hayson(r) for r in (
        _rec("m1", site=True, **({"tz": tz} if tz else {}), area={"_kind": "number", "val": 1000, "unit": "ft²"}),
        _rec("m1.m", equip=True, meter=True, elec=True, siteRef="@m1"),
        _rec("m1.kwh", point=True, his=True, kind="Number", unit="kWh", equipRef="@m1.m", siteRef="@m1",
             tz=tagged, elec=True, energy=True, sensor=True))], "site")
    return app, calc_library.install(app, "eui", "admin@example.com")["id"]


def _tick(app, at):
    for _ in range(20):
        rs = calc_engine.tick(app, int(at.timestamp() * 1000))
        assert all(r["error"] is None for r in rs), rs
        if not any(r.get("behind") for r in rs):
            return


def _write(app, rows):
    with app.pool.connection() as conn:
        hist.write_point_values(conn, [(PT, v, t.astimezone(timezone.utc), "kWh") for t, v in rows])


def _out(app, cid):
    d = calcs.get(app, cid)["definition"]
    [row] = calcs.bind(app, d, cid)["bound"]
    with app.pool.connection() as conn:
        t, v = hist.read_arrays(conn, row["output"])
    return {datetime.fromtimestamp(a / 1000, Z).date().isoformat(): round(float(b), 4) for a, b in zip(t, v)}


def test_a_register_read_every_three_hours_piecewise_equals_at_once(tmp_path):
    """Read at 01:30, 04:30, ... 22:30: each day's first rise closes at 01:30 from 22:30 the day before, three
    hours back, past the old hour's margin."""
    reads, x, t = [], 1000.0, D0 - timedelta(hours=1, minutes=30)
    while t <= NOW:
        x += 30.0 + (t.hour % 5)
        reads.append((t, x))
        t += timedelta(hours=3)
    bit, bit_id = _app(tmp_path / "bit")
    once, once_id = _app(tmp_path / "once")
    try:
        done = 0
        for k in range(1, 40):  # a batch of readings every 4 hours, each followed by a pass
            at = min(NOW, D0 + timedelta(hours=4 * k))
            got = [r for r in reads if r[0] <= at]
            _write(bit, got[done:])
            done = len(got)
            _tick(bit, at + timedelta(minutes=5))
            if at >= NOW:
                break
        _write(once, reads)
        _tick(once, NOW)
        b, o = _out(bit, bit_id), _out(once, once_id)
        assert len(o) >= DAYS - 1, o
        assert b == o, {d: (b.get(d), o.get(d)) for d in sorted(set(b) | set(o)) if b.get(d) != o.get(d)}
    finally:
        bit.close()
        once.close()


def _hourly(app, a, b):
    x, rows = 0.0, []
    while a <= b:
        x += 10.0 + a.hour
        rows.append((a, x))
        a = (a.astimezone(timezone.utc) + timedelta(hours=1)).astimezone(a.tzinfo)
    _write(app, rows)


def _stamps(app, cid):
    """{each stored value's local time: the value}, and the point it is stored in."""
    [row] = calcs.bind(app, calcs.get(app, cid)["definition"], cid)["bound"]
    with app.pool.connection() as conn:
        t, v = hist.read_arrays(conn, row["output"])
    return {datetime.fromtimestamp(a / 1000, Z).isoformat(): round(float(b), 1) for a, b in zip(t, v)}


def test_days_stored_on_the_meters_tagged_clock_are_computed_again_once(tmp_path, monkeypatch):
    """#614: a New York site whose meter is tagged UTC, its daily values stored with UTC days by the code before. The
    step at start has the engine compute them all again on New York's days, none left over; it runs once."""
    from baler.single import energy

    app, cid = _app(tmp_path / "old", tagged="UTC")
    fresh, fresh_id = _app(tmp_path / "fresh")
    spans = "SELECT calc_id, target, start_ts, end_ts FROM calc_spans"
    try:
        for a in (app, fresh):
            _hourly(a, D0 - timedelta(hours=3), NOW)
        with monkeypatch.context() as m:
            was = energy.TEMPLATE.replace("tz = ZONES.get(sid)", "tz = None")
            assert was != energy.TEMPLATE
            m.setattr(energy, "TEMPLATE", was)
            _tick(app, NOW)
            calcs.save(app, {**calcs.get(app, cid)["definition"], "id": cid, "expr": "e * 1.0"}, "admin@example.com")
            for _ in range(3):  # a changed version, staged on UTC days too
                _tick(app, NOW)
        old = _stamps(app, cid)
        assert old and all("T20:00" in t for t in old), old
        later = NOW + timedelta(days=1)
        with app.pool.connection() as conn:
            readings = hist.read_arrays(conn, PT)[1].tolist()
            staged = conn.execute("SELECT version, state FROM calc_stage WHERE calc_id = ? AND kind = 'pending'", (cid,)).fetchone()
            assert staged == (2, "ready"), staged
            conn.execute("DELETE FROM meta WHERE k = 'energy_site_days'")  # a file from before the step
        energy.recompute_days(app)
        with app.pool.connection() as conn:
            assert conn.execute(spans).fetchall() == []
            assert conn.execute("SELECT state FROM calc_stage WHERE calc_id = ? AND version = 2", (cid,)).fetchone() == ("staging",)
        for a in (app, fresh):
            _tick(a, later)
        got = _stamps(app, cid)
        assert got == _stamps(fresh, fresh_id) and len(got) == DAYS and all("T00:00" in t for t in got), got
        with app.pool.connection() as conn:
            assert hist.read_arrays(conn, PT)[1].tolist() == readings
            done = conn.execute(spans).fetchall()
        energy.recompute_days(app)  # the next start
        with app.pool.connection() as conn:
            assert done and conn.execute(spans).fetchall() == done
    finally:
        app.close()
        fresh.close()


def _old_days(app, cid, monkeypatch):
    """The calc computed by the code before #614 (days cut on the meter's tagged UTC clock)."""
    from baler.single import energy

    with monkeypatch.context() as m:
        m.setattr(energy, "TEMPLATE", energy.TEMPLATE.replace("tz = ZONES.get(sid)", "tz = None"))
        _tick(app, NOW)
    old = _stamps(app, cid)
    assert old and all("T20:00" in t for t in old), old


def test_a_daily_energy_calc_deleted_before_the_upgrade_and_restored_after_is_computed_again(tmp_path, monkeypatch):
    """#619: deleted before the step at start (which sees only live calcs) and restored after it, its old spans came
    back with it, so its old UTC days stayed and new site days were put after them. Restored, it is computed again
    in full, on the site's days only, as a calc computed fresh."""
    from baler.single import energy

    app, cid = _app(tmp_path / "old", tagged="UTC")
    fresh, fresh_id = _app(tmp_path / "fresh")
    try:
        for a in (app, fresh):
            _hourly(a, D0 - timedelta(hours=3), NOW + timedelta(days=1))
        _old_days(app, cid, monkeypatch)
        assert calcs.delete(app, cid, "admin@example.com", force=True, reason="tidying")
        with app.pool.connection() as conn:
            conn.execute("DELETE FROM meta WHERE k = 'energy_site_days'")  # a file from before the step
        energy.recompute_days(app)  # the upgrade: the deleted calc is not live, so not seen
        calcs.restore(app, cid, "admin@example.com", "wanted after all")
        with app.pool.connection() as conn:
            assert conn.execute("SELECT count(*) FROM calc_spans WHERE calc_id = ?", (cid,)).fetchone()[0] == 0
        later = NOW + timedelta(days=1)
        for a in (app, fresh):
            _tick(a, later)
        got = _stamps(app, cid)
        assert got == _stamps(fresh, fresh_id) and all("T00:00" in t for t in got), got
    finally:
        app.close()
        fresh.close()


def test_an_edit_of_a_switched_off_daily_energy_calc_after_the_upgrade_waits_to_be_accepted(tmp_path, monkeypatch):
    """#619: the step at start clears a daily-energy calc's spans to compute it again; switched off, it is not
    computed before it is edited, and an edit then went live at once, as for a calc that never stored a value."""
    from baler.single import energy

    app, cid = _app(tmp_path / "old", tagged="UTC")
    try:
        _hourly(app, D0 - timedelta(hours=3), NOW)
        _old_days(app, cid, monkeypatch)
        with app.pool.connection() as conn:
            conn.execute("UPDATE calcs SET enabled = 0 WHERE id = ?", (cid,))
            conn.execute("DELETE FROM meta WHERE k = 'energy_site_days'")
        energy.recompute_days(app)
        out = calcs.save(app, {**calcs.get(app, cid)["definition"], "id": cid, "expr": "e * 1.0"}, "admin@example.com")
        assert out["state"] == "pending", out
    finally:
        app.close()


def test_daily_energy_in_a_zone_whose_clock_changes_at_midnight(tmp_path):
    """8 Mar 2026 has no 00:00 in Havana: energy_daily() in a script raised; the day starts at 01:00."""
    app, _cid = _app(tmp_path, tz="Havana", tagged="UTC")
    try:
        hav = ZoneInfo("America/Havana")
        _hourly(app, datetime(2026, 3, 5, 22, tzinfo=hav), datetime(2026, 3, 11, 2, tzinfo=hav))
        site = app.backend.read_filter("site", 1)[0]["id"].id
        r = app.console.run(f"[str(t) for t in energy_daily('{site}', '2026-03-06..2026-03-10').index]", None, wall_s=60, cpu_s=60)
        assert r["ok"], r["error"]
        assert "2026-03-08 01:00:00-04:00" in str(r["value"]) and str(r["value"]).count("2026-03-") == 5, r["value"]
    finally:
        app.close()


def test_a_site_with_no_time_zone_says_so(tmp_path):
    from baler.single import energy

    app, _cid = _app(tmp_path, tz=None)
    try:
        _hourly(app, D0, NOW)
        assert energy.summary(app, "2026-06-02")["totals"]["zone_note"].endswith(
            ": M1 has no time zone set, so the server's, UTC, is used, its meter points are tagged New_York")
    finally:
        app.close()
