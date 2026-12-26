"""New data recomputes from the new data, not from a dead input's last reading (review of fbe78e4, M6).

An edge-paired calc (its readings pair with the one before: a register's rise) recomputes new data from the inputs'
last reading before it (before_new), so the first new reading's rise is counted. At fbe78e4 that was the minimum
over every input, so an "all" calc over meters with one meter dead for weeks recomputed back to the dead meter's
last reading on every pass. It is the minimum over the inputs that have new data in this pass.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

import pytest

oh = pytest.importorskip("openhay")
pytest.importorskip("pyoxigraph")
pytest.importorskip("pandas")

from baler.single import calc_engine, calcs
from baler.single import history as hist

Z = ZoneInfo("America/New_York")
D0 = datetime(2026, 5, 1, tzinfo=Z)
N, DAYS = 3, 10


def _rec(i, **tags):
    return {"id": {"_kind": "ref", "val": i}, "dis": i.upper(),
            **{k: ({"_kind": "marker"} if v is True else {"_kind": "ref", "val": v[1:]}
                   if isinstance(v, str) and v.startswith("@") else v) for k, v in tags.items()}}


def test_new_data_isnt_recomputed_from_a_dead_inputs_last_reading(tmp_path, monkeypatch):
    from baler.haystack_import import import_records
    from baler.single.app import App

    recs = [_rec("s", site=True, tz="New_York")]
    for i in range(N):
        recs += [_rec(f"s.m{i}", equip=True, meter=True, elec=True, siteRef="@s"),
                 _rec(f"s.k{i}", point=True, his=True, kind="Number", unit="kWh", equipRef=f"@s.m{i}", siteRef="@s",
                      tz="New_York", elec=True, energy=True, sensor=True)]
    app = App(tmp_path / "a", graph_in_memory=True)
    try:
        import_records(app.store, [oh.from_hayson(r) for r in recs], "site")
        cid = calcs.save(app, {"name": "all meters", "shape": "series", "targets": "site",
                                   "inputs": {"m": {"all": "elec and energy and sensor", "unit": "kWh"}}, "fold": "expr",
                                   "interval": "1day", "unit": "kWh",
                                   "expr": "result = m.diff().clip(lower=0).sum(axis=1).resample('1D').sum()"},
                         "admin@example.com")["id"]
        assert calc_engine.edge_paired(calcs.get(app, cid)["definition"])
        grid = [D0 + timedelta(minutes=15 * j) for j in range(DAYS * 96)]
        rows = []
        for i in range(N):
            for j, t in enumerate(grid):
                if i == 0 and t > D0 + timedelta(days=2):
                    break  # meter 0 dead after day 2
                rows.append((f"urn:point:haystack/site/s.k{i}", 1000.0 + j, t.astimezone(timezone.utc), "kWh"))
        with app.pool.connection() as conn:
            hist.write_point_values(conn, rows)
        end = grid[-1]

        def tick(at):
            for _ in range(20):
                rs = calc_engine.tick(app, int(at.timestamp() * 1000))
                assert all(r["error"] is None for r in rs), rs
                if not any(r.get("behind") for r in rs):
                    return

        tick(end + timedelta(minutes=5))
        seen = []
        real = calc_engine._spans

        def spans(*a, **k):
            got = real(*a, **k)
            seen.extend(got)
            return got

        monkeypatch.setattr(calc_engine, "_spans", spans)
        t = end + timedelta(minutes=15)
        with app.pool.connection() as conn:
            hist.write_point_values(conn, [(f"urn:point:haystack/site/s.k{i}", 5000.0, t.astimezone(timezone.utc), "kWh")
                                           for i in range(1, N)])
        tick(t + timedelta(minutes=5))
        assert seen, "nothing recomputed for the new data"
        start = min(a for a, _b in seen)
        # from the start of the last bucket computed (the day before: it may have been partial), not day 2
        day_before = int((t - timedelta(days=2)).timestamp() * 1000)
        assert start >= day_before, (
            f"recomputed from {datetime.fromtimestamp(start / 1000, Z)}: the dead meter's last reading, not the new "
            "data's day")
    finally:
        app.close()
