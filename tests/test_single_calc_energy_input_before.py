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


def _app(path):
    from baler.haystack_import import import_records
    from baler.single.app import App

    app = App(path, graph_in_memory=True)
    import_records(app.store, [oh.from_hayson(r) for r in (
        _rec("m1", site=True, tz="New_York", area={"_kind": "number", "val": 1000, "unit": "ft²"}),
        _rec("m1.m", equip=True, meter=True, elec=True, siteRef="@m1"),
        _rec("m1.kwh", point=True, his=True, kind="Number", unit="kWh", equipRef="@m1.m", siteRef="@m1",
             tz="New_York", elec=True, energy=True, sensor=True))], "site")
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
