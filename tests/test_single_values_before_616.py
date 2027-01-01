"""#616: working out which sensors are stuck read two queries per open "Sensor flatlined" alarm (each one's held value,
history.value_before). history.values_before reads them for many points at once, with the same answer."""

from __future__ import annotations

import random
from datetime import datetime, timedelta, timezone

import pytest

pytest.importorskip("pyoxigraph")

UTC = timezone.utc
U = "urn:point:haystack/site/v616."


@pytest.fixture(scope="module")
def app(tmp_path_factory):
    from baler.single import history as hist
    from baler.single.app import App

    app = App(tmp_path_factory.mktemp("v616"), graph_in_memory=True)
    t0 = datetime(2026, 11, 1, tzinfo=UTC)
    rnd = random.Random(616)
    old, new = [], []
    for k in range(30):  # some in chunks only, some in hot rows only, some both, one with text readings
        n = rnd.randint(1, 60)
        for j in range(n):
            t = t0 + timedelta(hours=rnd.uniform(0, 24 * 20))
            v = f"s{j}" if k == 7 else round(rnd.uniform(0, 100), 2)
            (old if (k % 3 != 1 and j % 2 == 0) or k % 3 == 0 else new).append((U + str(k), v, t, None))
    with app.pool.connection() as conn:
        hist.write_point_values(conn, old)
        hist.compact(conn)
        hist.write_point_values(conn, new)
    yield app, t0
    app.close()


def test_values_before_gives_what_value_before_gives(app):
    from baler.single import history as hist

    app, t0 = app
    rnd = random.Random(1)
    asks = [(U + str(k), int((t0 + timedelta(hours=rnd.uniform(-24, 24 * 21))).timestamp() * 1000)) for k in range(32)]
    with app.pool.connection() as conn:
        want = {u: hist.value_before(conn, u, ms) for u, ms in asks}
        got = hist.values_before(conn, asks)
    assert got == {u: v for u, v in want.items() if v is not None}
    assert len(got) > 10 and any(v is None for v in want.values())  # both kinds of answer were asked about


def test_values_before_reads_many_points_in_a_fixed_number_of_queries(app):
    from baler.single import history as hist

    app, t0 = app
    ms = int((t0 + timedelta(days=30)).timestamp() * 1000)
    with app.pool.connection() as conn:
        conn.point_ids([U + str(k) for k in range(30)])  # the ids, as a page view already holds them
        said: list[str] = []
        conn.sql.set_trace_callback(said.append)
        hist.values_before(conn, [(U + str(k), ms) for k in range(30)])
        conn.sql.set_trace_callback(None)
    reads = [q for q in said if "FROM hot" in q or "FROM chunks" in q or "JOIN hot" in q or "JOIN chunks" in q]
    assert len(reads) == 2, said
