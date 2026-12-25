"""calc_quality.faults reads a target's sensor-health periods once per run: by point, through an index (before:
a scan of every alarm, 54 ms a call at 435k rows, most of a steady series run's cost)."""

from __future__ import annotations

import pytest

pytest.importorskip("pyoxigraph")


def test_a_points_periods_are_read_through_an_index(tmp_path, monkeypatch):
    from baler.single import calc_quality
    from baler.single.app import App

    app = App(tmp_path / "d", graph_in_memory=True)
    try:
        plans = []
        with app.pool.connection() as conn:
            conn.executemany("INSERT INTO alarms (rule_id, point_uri, message, severity, opened_at) VALUES (?,?,?,?,?)",
                             [(f"r{i % 7}", f"urn:p:{i % 500}", "m", "warning", float(i)) for i in range(5000)])
            real = conn.execute

            def spy(sql, *a, **k):
                if sql.lstrip().startswith("SELECT id, point_uri"):
                    plans.append(" ".join(str(r[-1]) for r in real("EXPLAIN QUERY PLAN " + sql, *a, **k).fetchall()))
                return real(sql, *a, **k)

            monkeypatch.setattr(calc_quality, "health_ids", lambda c: ([3], ["r1"]))
            monkeypatch.setattr(conn, "execute", spy)
            got = calc_quality.faults(conn, ["urn:p:1", "urn:p:2"], 0, 10**13, 10**13)
        assert plans and "alarms_point" in plans[0] and "SCAN alarms" not in plans[0], plans
        assert len(got["urn:p:1"]) == 2  # r1 on point 1: i = 1 and 3501
    finally:
        app.close()
