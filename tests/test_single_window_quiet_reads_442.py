"""#442: what alarms.window_quiet reads from history is bounded. A change-of-value point unchanged past a day on
equipment that reports is judged without reading history (its last reading and its mates' are points.last_ts); an
equipment gone quiet has each of its points read once a call, not once per quiet mate; an unchanged quiet polled
point is not read again by the next rule or the next pass, and is read again once a new reading arrives. Its
answers are those of the reading-everything definition it replaced (kept below as the oracle)."""

from __future__ import annotations

import random
import time
from datetime import datetime, timedelta, timezone

import pytest

oh = pytest.importorskip("openhay")
pytest.importorskip("pyoxigraph")

UTC = timezone.utc
U = "urn:point:haystack/site/"


def _records(ne, npts, cov_of):
    out = [{"id": {"_kind": "ref", "val": "s"}, "dis": "S", "site": {"_kind": "marker"}, "tz": "New_York"}]
    for e in range(ne):
        out.append({"id": {"_kind": "ref", "val": f"e{e}"}, "dis": f"E{e}", "equip": {"_kind": "marker"},
                    "siteRef": {"_kind": "ref", "val": "s"}})
        for p in range(npts):
            r = {"id": {"_kind": "ref", "val": f"e{e}.p{p}"}, "dis": f"E{e} P{p}", "point": {"_kind": "marker"},
                 "his": {"_kind": "marker"}, "kind": "Number", "tz": "New_York",
                 "equipRef": {"_kind": "ref", "val": f"e{e}"}, "siteRef": {"_kind": "ref", "val": "s"}}
            if cov_of(e, p):
                r["hisMode"] = "cov"
            out.append(r)
    # a change-of-value point with no equipment
    out.append({"id": {"_kind": "ref", "val": "lone"}, "dis": "Lone", "point": {"_kind": "marker"},
                "his": {"_kind": "marker"}, "kind": "Number", "tz": "New_York", "hisMode": "cov",
                "siteRef": {"_kind": "ref", "val": "s"}})
    return out


def _app(tmp, ne, npts, cov_of, rows_of):
    from baler.haystack_import import import_records
    from baler.single import history as hist
    from baler.single.app import App

    app = App(tmp, graph_in_memory=True)
    import_records(app.store, [oh.from_hayson(r) for r in _records(ne, npts, cov_of)], "site")
    rows = [r for e in range(ne) for p in range(npts) for r in rows_of(e, p, f"{U}e{e}.p{p}")]
    rows += rows_of(None, None, f"{U}lone")
    with app.pool.connection() as conn:
        hist.write_point_values(conn, [r for r in rows if r])
    return app


def _refs(ne, npts):
    from baler import haystack_api as ha

    uris = [f"{U}e{e}.p{p}" for e in range(ne) for p in range(npts)] + [f"{U}lone"]
    return {ha.uri_to_ref(u): u for u in uris}


@pytest.fixture
def reads(monkeypatch):
    from baler.single import history

    n = {"q": 0}
    orig = history.samples_before

    def counted(*a, **k):
        n["q"] += 1
        return orig(*a, **k)

    monkeypatch.setattr(history, "samples_before", counted)
    return n


def _oracle(app, refs, now):
    """The definition before its reads were bounded (f6ad92e1): every quiet point's last readings, and every mate's
    of a change-of-value point quiet past its own allowance, read afresh."""
    from baler.single import alarms, history, rule_verdict, validity
    from baler.single import findings as fx

    vs = alarms.validity_setting(app)
    floor_s, factor = vs["floor_minutes"] * 60, vs["factor"]
    with app.pool.connection() as conn:
        last = {u: None if t is None else t / 1000 for u, t in conn.execute(
            f"SELECT uri, last_ts FROM points WHERE uri IN ({','.join('?' * len(refs))})", list(refs.values()))}
        out = {p: rule_verdict.NO_READINGS for p, u in refs.items() if last.get(u) is None}
        quiet = {p: u for p, u in refs.items() if p not in out and now - last[u] > floor_s}
        import openhay

        from baler import haystack_api as ha

        recs = {ha.ref_to_uri(r["id"].id): r for r in app.backend.read_ids(
            [openhay.Ref(ha.uri_to_ref(u)) for u in quiet.values()]) if r}
        pm = fx._point_map(app)
        mates: dict = {}
        for u, (e, _s) in pm.items():
            if e is not None:
                mates.setdefault(e, []).append(u)
        ms = int(now * 1000) + 1

        def times(u):
            return [t / 1000 for t, _v in history.samples_before(conn, u, ms, validity.N_GAPS + 1)]

        for p, u in quiet.items():
            cov = alarms._is_cov(recs.get(u))
            pt = {"times": times(u), "cov": cov}
            if cov and now - last[u] > validity.cov_allowance(floor_s):
                e = (pm.get(u) or (None, None))[0]
                if e is not None:
                    pt["equip_times"] = [t for m in mates.get(e, []) if m != u for t in times(m)]
            ok, why = validity.validity(pt, now, factor=factor, floor_s=floor_s, source=vs["source"])
            if not ok:
                out[p] = why + ("" if (cov or why == "no reading") else alarms.COV_HINT)
    return out


def test_a_change_of_value_point_on_reporting_equipment_reads_no_history(tmp_path, reads):
    """The reviewer's shape, smaller: 5 change-of-value points per equipment unchanged for 30 h, its 15 other points
    reporting every 5 minutes. Before: every quiet point's readings and all 19 mates' for each, every pass."""
    from baler.single import alarms

    ne, npts = 30, 20
    now = datetime.now(UTC)

    def rows(e, p, u):
        if e is None:
            return []
        if p < 5:
            return [(u, float(k), now - timedelta(hours=30 + 5 * k), None) for k in range(4)]
        return [(u, 50.0 + k % 7, now - timedelta(minutes=2 + 5 * k), None) for k in range(30)]

    app = _app(tmp_path, ne, npts, lambda e, p: p < 5, rows)
    try:
        refs = _refs(ne, npts)
        t = time.time()
        got = alarms.window_quiet(app, refs, t)
        assert reads["q"] == 0, reads["q"]
        assert got == _oracle(app, refs, t)
        assert {refs[k].removeprefix(U) for k in got} == {"lone"}  # its equipment reports: judged
    finally:
        app.close()


def test_a_quiet_equipment_reads_each_point_once_and_a_quiet_point_once_a_while(tmp_path, reads):
    """An equipment gone quiet for 30 h, every point change-of-value: each of its points is read once a call (before:
    once per quiet mate, n x n); the next call (the next rule, the next pass) reads none again; a new reading on a
    point makes it read afresh, and its answer moves with it."""
    from baler.single import alarms
    from baler.single import history as hist

    ne, npts = 6, 20
    now = datetime.now(UTC)

    def rows(e, p, u):
        if e is None:
            return []
        h = 30 if e < 3 else 3  # equips 0-2: every point quiet 30 h; 3-5: polled, quiet 3 h
        return [(u, 50.0 + k % 3, now - timedelta(hours=h, minutes=15 * k), None) for k in range(30)]

    app = _app(tmp_path, ne, npts, lambda e, p: e < 3, rows)
    try:
        refs = _refs(ne, npts)
        t = time.time()
        got = alarms.window_quiet(app, refs, t)
        assert reads["q"] <= ne * npts, reads["q"]  # before: 3 x 20 x 20 + 3 x 20
        assert got == _oracle(app, refs, t)
        assert len(got) == ne * npts + 1  # and the lone point, which has no readings
        reads["q"] = 0
        assert alarms.window_quiet(app, refs, t + 60) == got
        assert reads["q"] == 0, reads["q"]
        # a new reading on one mate of equip 0 (so its equipment reports) and on one polled point of equip 3
        with app.pool.connection() as conn:
            hist.write_point_values(conn, [(f"{U}e0.p1", 1.0, datetime.now(UTC), None),
                                           (f"{U}e3.p1", 1.0, datetime.now(UTC), None)])
        t2 = time.time() + 1  # after the new readings (stored to the millisecond, rounded)
        reads["q"] = 0
        got2 = alarms.window_quiet(app, refs, t2)
        assert got2 == _oracle(app, refs, t2)
        short = {refs[k].removeprefix(U) for k in got2}
        assert not any(k.startswith("e0.") for k in short) and "e3.p1" not in short and "e3.p2" in short, sorted(short)
    finally:
        app.close()


def test_the_answers_are_the_reading_everything_definition(tmp_path):
    """Mixed shapes, at several moments: change-of-value and polled points, quiet or not, an equipment with one mate
    still reporting, a last reading that is null, a reading after `now`, a point with one reading, one with none,
    a change-of-value point with no equipment."""
    from baler.single import alarms

    ne, npts = 12, 6
    now = datetime.now(UTC)
    rnd = random.Random(442)
    kind = {(e, p): rnd.choice(["cov30", "cov6", "fresh", "polled3h", "polled10h", "one", "none", "nulllast",
                                "future", "hourly"]) for e in range(ne) for p in range(npts)}

    def rows(e, p, u):
        k = "cov30" if e is None else kind[e, p]
        mk = {"cov30": lambda j: now - timedelta(hours=30 + 3 * j), "cov6": lambda j: now - timedelta(hours=6 + 3 * j),
              "fresh": lambda j: now - timedelta(minutes=3 + 15 * j),
              "polled3h": lambda j: now - timedelta(hours=3, minutes=15 * j),
              "polled10h": lambda j: now - timedelta(hours=10, minutes=15 * j),
              "hourly": lambda j: now - timedelta(minutes=50 + 60 * j),
              "nulllast": lambda j: now - timedelta(minutes=5 + 60 * j),
              "future": lambda j: now + timedelta(hours=1) - timedelta(hours=27 + j)}
        if k == "none":
            return []
        if k == "one":
            return [(u, 1.0, now - timedelta(hours=5), None)]
        out = [(u, float(j), mk[k](j), None) for j in range(25)]
        if k == "nulllast":
            out[0] = (u, None, now - timedelta(minutes=1), None)
        if k == "future":
            out.append((u, 9.0, now + timedelta(hours=1), None))
        return out

    app = _app(tmp_path, ne, npts, lambda e, p: kind[e, p] in ("cov30", "cov6", "nulllast", "future")
               or (e % 3 == 0), rows)
    try:
        refs = _refs(ne, npts)
        t0 = time.time()
        for dt in (0, 3600, 6 * 3600, 26 * 3600, -1800):
            t = t0 + dt
            assert alarms.window_quiet(app, refs, t) == _oracle(app, refs, t), dt
    finally:
        app.close()
