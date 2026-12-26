"""Single-node's in-memory record index (baler.single.records) and the
text-built hisRead rows: each must give exactly what the uncached path
gives, and stay in step after writes."""

from __future__ import annotations

import json
import math
from datetime import datetime, timedelta, timezone

import numpy as np
import pytest

oh = pytest.importorskip("openhay")
pytest.importorskip("pyoxigraph")

import synthetic_dataset as dataset

from baler import haystack_api as ha
from baler.single import history as hist

UTC = timezone.utc

FILTERS = [
    "point", "equip", "site", "ahu", "point and equipRef->ahu", "temp and sensor",
    "discharge and air and temp and sensor", 'point and kind=="Number"', "point and not his",
    'point and unit=="°F"', 'equip and siteRef->dis=="Riverside Hospital"',
    'point and equipRef->siteRef->geoCity=="Boston"', "vav or ahu", "not point", 'bid=="s1.ahu1.dat"',
    "sp and not air", 'point and kind!="Number"', "dis", "point and equipRef", "id", "his and curVal > 60°F",
]


@pytest.fixture()
def app(tmp_path):
    from baler.haystack_import import import_records
    from baler.single.app import App

    a = App(tmp_path, graph_in_memory=True)
    # the index must give what the uncached path gives; the reporting check's curStatus on top of it (acceptance
    # A9, which that path doesn't have) is test_single_point_status's
    a.backend.records.overlay = None
    rows = [oh.from_hayson(r) for r in json.loads(json.dumps(dataset.records(dataset.SMALL)))]
    import_records(a.store, rows, "site")
    pts = {r["bid"]: r for r in dataset.point_records(dataset.SMALL)}
    ts = dataset.timestamps(dataset.YEAR_START, dataset.YEAR_START + timedelta(days=1))
    with a.pool.connection() as conn:
        for bid in ("s1.ahu1.dat", "s1.ahu1.sfs", "s1.ahu1.vav01.zat"):
            uri = f"urn:point:haystack/site/{bid}"
            vals = dataset.series(pts[bid], ts)
            hist.write_point_values(conn, [(uri, v.item(), datetime.fromtimestamp(int(t), UTC))
                                           for t, v in zip(ts, vals)])
    yield a
    a.close()


def _canon(rows):
    return sorted(json.dumps({k: ha._hayson(v) for k, v in r.items()}, sort_keys=True, default=str) for r in rows)


def _both(backend, flt):
    idx = backend.records
    backend.records = None
    try:
        old = backend.read_filter(flt, None)
    finally:
        backend.records = idx
    return old, backend.read_filter(flt, None)


@pytest.mark.parametrize("flt", FILTERS)
def test_index_answers_match_the_sparql_path(app, flt):
    assert app.backend.records.match(ha._decode_refs(ha.hisquery.parse_query(flt).filter)) is not None
    old, new = _both(app.backend, flt)
    assert _canon(old) == _canon(new)


def test_index_follows_history_and_graph_writes(app):
    b, idx = app.backend, app.backend.records
    uri = "urn:point:haystack/site/s1.ahu1.dat"
    assert b.read_filter("his and curVal > 1000°F", None) == []
    builds = idx.rebuilds
    with app.pool.connection() as conn:
        hist.write_point_values(conn, [(uri, 1234.5, datetime(2026, 1, 3, tzinfo=UTC))])
    got = b.read_filter("his and curVal > 1000°F", None)
    assert [r["id"].id for r in got] == [ha.uri_to_ref(uri)] and got[0]["curVal"].val == 1234.5
    assert idx.rebuilds == builds  # a history write rebuilds just its point
    app.store.update(f'INSERT DATA {{ <{uri}> <urn:baler:haystack#hasTag> "fresh" }}')
    assert [r["id"].id for r in b.read_filter("fresh", None)] == [ha.uri_to_ref(uri)]
    assert idx.rebuilds == builds  # a graph write naming the record re-indexes it alone (and its referrers)
    app.store.update('INSERT DATA { <urn:baler:x> <urn:baler:y> "no entity named" }')
    b.read_filter("fresh", None)
    assert idx.rebuilds == builds + 1  # a write that names no entity: everything


def _fresh_build(app):
    uris = app.backend.records._all_uris()
    with app.pool.connection() as conn:
        return {u: dict(r) for u, r in ha.build_records(app.store, conn, uris).items()}


def test_incremental_index_equals_a_full_build_after_edits(app):
    from baler import record_edit

    b, idx = app.backend, app.backend.records
    b.read_filter("point", None)
    builds = idx.rebuilds
    equip = next(r for r in b.read_filter("equip", None) if b.read_filter(f"equipRef==@{r['id'].id}", None))
    e_uri = ha.ref_to_uri(equip["id"].id)
    pts = b.read_filter(f"equipRef==@{equip['id'].id}", None)
    # rename the equip: each of its points' equipRef carries the new dis
    record_edit.apply_edit(app.store, e_uri, {"dis": "Renamed AHU"})
    # tag a point, delete another record outright
    p0 = ha.ref_to_uri(pts[0]["id"].id)
    app.store.update(f'INSERT DATA {{ <{p0}> <urn:baler:haystack#hasTag> "commissioned" }}')
    victim = ha.ref_to_uri(pts[-1]["id"].id)
    with app.pool.connection() as conn:  # history outlives the record: it must not bring it back
        hist.write_point_values(conn, [(victim, 1.0, datetime(2026, 1, 3, tzinfo=UTC))])
    record_edit.delete_record(app.store, victim)
    got = {ha.ref_to_uri(r["id"].id): dict(r) for r in b.read_filter("id", None)}
    assert idx.rebuilds == builds and idx.incremental >= 1
    assert victim not in got
    assert got == _fresh_build(app)
    assert [ha.ref_to_uri(r["id"].id) for r in b.read_filter("commissioned", None)] == [p0]
    assert got[e_uri]["dis"] == "Renamed AHU"


def test_indexed_records_are_read_only_and_encode_like_plain_ones(app):
    recs = app.backend.read_filter("id", None)
    with pytest.raises(TypeError):
        recs[0]["x"] = 1
    for fmt in ("json", "zinc"):
        fast = oh.decode_grid(ha.encode_grid(ha._rows_grid(recs), fmt), fmt)
        slow = oh.decode_grid(ha.encode_grid(oh.Grid.from_rows([dict(r) for r in recs]), fmt), fmt)
        assert [dict(r) for r in fast.rows] == [dict(r) for r in slow.rows]


def test_nav_root_is_the_sites_and_a_site_lists_its_equips(app):
    root = app.backend.nav(None)
    assert sorted(r["dis"] for r in root) == sorted(r["dis"] for r in dataset.records(dataset.SMALL) if r.get("site"))
    s1 = next(r for r in root if r["dis"] == "Riverside Hospital")
    under = app.backend.nav(s1["navId"].id if isinstance(s1["navId"], oh.Ref) else s1["navId"])
    assert sorted(r["bid"] for r in under) == sorted(r["bid"] for r in dataset.records(dataset.SMALL)
                                                     if r.get("equip") and r["bid"].startswith("s1."))
    assert not any("equip" in r for r in root)  # a site is no equip


@pytest.mark.parametrize("fmt", ["json", "zinc", "json3"])
@pytest.mark.parametrize("unit", ["°F", None, "ft³/h"])
def test_text_his_rows_match_the_row_path(tmp_path, fmt, unit):
    """Nulls, a unitless point, the autumn DST hour and a value needing an
    exponent, built as text vs as datetimes and Numbers."""
    from baler.single.db import Pool

    pool = Pool(tmp_path / "h.db")
    uri = "urn:point:t"
    start = datetime(2026, 11, 1, 3, 0, tzinfo=UTC)
    rows = [(uri, None if i % 7 == 3 else (1e-7 if i == 5 else 50.0 + i / 8), start + timedelta(minutes=15 * i))
            for i in range(40)]
    with pool.connection() as conn:
        hist.write_point_values(conn, [r for r in rows if r[1] is not None])
        hist.write_point_values(conn, [(u, float("nan"), t) for u, v, t in rows if v is None])
        end = start + timedelta(hours=12)
        ts, vals, trunc = hist.his_arrays(conn, uri, start, end, 10_000)
        slow = hist.read_range_many(conn, [uri], start, end, 10_000)[uri][0]
    zone = oh.haystack_tz("New_York")
    meta = {"id": oh.Ref("t")}
    grid = oh.Grid(meta=meta, cols=[oh.Col("ts"), oh.Col("val")], rows=[])
    grid._rows_text = lambda f: hist.his_rows_text(ts, vals, "New_York", zone.key, unit, f)
    want = oh.Grid.from_rows([{"ts": t.astimezone(zone), "val": None if v is None or math.isnan(v) else oh.Number(v, unit)}
                              for t, v in slow], meta=meta, cols=["ts", "val"])
    got = oh.decode_grid(ha.encode_grid(grid, fmt), fmt)
    exp = oh.decode_grid(ha.encode_grid(want, fmt), fmt)
    assert not trunc and len(got.rows) == 40
    assert [dict(r) for r in got.rows] == [dict(r) for r in exp.rows]
    assert np.isnan(vals).sum() == sum(1 for r in rows if r[1] is None)


def test_zinc_cells_survive_units_the_value_encoder_refuses():
    from baler.single.records import _zinc_cell

    # openhay refuses ft³/h (outside the Haystack unit database) and its grid codec drops it;
    # the cell keeps it, as zinc's unit grammar allows - and matches the uncached path
    cell = _zinc_cell(json.dumps({"_kind": "number", "val": 5, "unit": "ft³/h"}))
    want = ha.encode_grid(oh.Grid.from_rows([{"v": oh.Number(5.0, "ft³/h")}]), "zinc").rstrip("\n").split("\n")[2]
    assert cell == want == "5ft³/h"


def test_site_lookup_by_forward_walk_matches_the_bound_query(app, monkeypatch):
    uris = app.backend.records._all_uris()
    bound = ha._site_of(app.store, uris)
    monkeypatch.setattr(ha, "_SITE_WALK_MIN", 1)
    walked = ha._site_of(app.store, uris)
    assert walked == bound and len(walked) == len(uris) - 2  # every entity but the two sites themselves


def test_read_without_a_limit_returns_every_match_like_haxall(app):
    """Haxall and SkySpark answer a plain `read` with every match. A client that
    doesn't know Baler's `after` paging must not see a first page and stop."""
    b = app.backend
    assert b.read_limit == 0
    n = len(dataset.records(dataset.SMALL))
    g = ha.dispatch(b, "read", oh.Grid.from_rows([{"filter": "id"}]))
    assert len(g.rows) == n and "incomplete" not in g.meta
    # paging is there when the client asks for it
    g = ha.dispatch(b, "read", oh.Grid.from_rows([{"filter": "id", "limit": oh.Number(100)}]))
    assert len(g.rows) == 100 and "incomplete" in g.meta and isinstance(g.meta["after"], oh.Ref)
    # the scale profile's server-side default (Baler#244) would have cut the same read short
    b.read_limit = 100
    assert len(ha.dispatch(b, "read", oh.Grid.from_rows([{"filter": "id"}])).rows) == 100


def test_change_log_can_be_read_while_writes_append():
    """`list(deque)` racing appends raised 'deque mutated during iteration'
    on the free-threaded build (soak, 2026-12-21): the index reads a
    snapshot taken under the log's lock."""
    import itertools
    import threading

    from baler.single.graph import LocalStore

    store = LocalStore()
    stop = threading.Event()

    def write():
        i = 0
        while not stop.is_set():
            store.update(f'INSERT DATA {{ <urn:point:race{i % 50}> <urn:x:p> "{i}" }}')
            i += 1

    threads = [threading.Thread(target=write) for _ in range(4)]
    for t in threads:
        t.start()
    try:
        for _ in range(3000):
            snap = store.changes_snapshot()
            assert all(a[0] < b[0] for a, b in itertools.pairwise(snap))
    finally:
        stop.set()
        for t in threads:
            t.join()


def test_naming_a_write_is_linear_in_its_text():
    """Code scanning #72: which records a write names was a findall whose
    `[^>\\s]*` ran from every `<` to the end of the text, so a string value
    of 20 000 unclosed `<urn:site:` took seconds per write. Now under a
    tenth of a second, and the record written is still the one named."""
    import time

    from baler import sparql_terms as sq
    from baler.single.graph import LocalStore

    store = LocalStore()
    value = sq.lit("<urn:site:" * 20_000)
    t0 = time.perf_counter()
    store.update(f"INSERT DATA {{ <urn:point:p1> <urn:x:note> {value} }}")
    assert time.perf_counter() - t0 < 1.0
    assert store.changes_snapshot()[-1][1] == frozenset({"urn:point:p1"})


def test_canonical_hayson_in_batches_matches_one_pass(app, monkeypatch):
    """canonical_hayson works in batches so a 100k-record read doesn't build
    one 5 GB round trip (soak, 2026-12-21); a batch edge must change nothing."""
    from baler.single import records as rec

    recs = app.backend.read_filter("point", None)
    rec.canonical_hayson(recs)
    one = [r.hay for r in recs]
    for r in recs:
        r.hay = None
    monkeypatch.setattr(rec, "_CANON_BATCH", 7)
    rec.canonical_hayson(recs)
    assert len(recs) > 7 and [r.hay for r in recs] == one


def test_a_streamed_read_is_the_same_text_as_one_piece(app, monkeypatch):
    """A long read goes out in pieces (a full read at 100k OOM-killed a 4 GB
    server, soak 2026-12-21); the pieces must join to exactly what one-piece
    encoding gives, in zinc and in Hayson, across batch edges."""
    from baler import haystack_api as ha
    monkeypatch.setattr(ha, "STREAM_ROWS", 5)
    monkeypatch.setattr(ha, "_STREAM_BATCH", 7)
    recs = app.backend.read_filter("point or equip or site", None)
    assert len(recs) > 20
    grid = ha._rows_grid(recs)  # as the read op builds it
    for fmt in ("zinc", "json"):
        for r in recs:
            r.hay = r.zinc = None
        whole = ha.encode_grid(grid, fmt)
        for r in recs:
            r.hay = r.zinc = None
        assert "".join(ha.encode_grid_stream(grid, fmt)) == whole
    monkeypatch.setattr(ha, "STREAM_ROWS", 10**9)
    assert ha.encode_grid_stream(grid, "zinc") is None


def test_concurrent_writes_and_reads_leave_the_index_equal_to_a_full_build(app):
    """Writers keep the index current while readers share it: hammer both at once (on a
    free-threaded build this is real parallelism), then the index must equal a fresh build,
    every reader must have seen whole records, and a writer must see its own write at once."""
    import threading

    from baler import record_edit

    b = app.backend
    pts = [ha.ref_to_uri(r["id"].id) for r in b.read_filter("point", None)]
    errors: list = []
    stop = threading.Event()

    def writer(k):
        try:
            with hist.writer("engine", "test setup"):  # a new thread has no writer (review 4 of c20b640, M1)
                _write(k)
        except Exception as exc:  # noqa: BLE001
            errors.append(repr(exc))

    def _write(k):
        for n in range(40):
            uri = pts[(k * 40 + n) % len(pts)]
            record_edit.apply_edit(app.store, uri, {"set": {"soakTag": f"w{k}-{n}"}})
            got = b.read_filter(f'soakTag=="w{k}-{n}"', None)  # its own write, straight away
            if [ha.ref_to_uri(r["id"].id) for r in got] != [uri]:
                errors.append(("own write not visible", k, n, len(got)))
            with app.pool.connection() as conn:
                hist.write_point_values(conn, [(uri, float(n), datetime(2026, 2, 1, tzinfo=UTC)
                                                + timedelta(minutes=n))])

    def reader():
        try:
            while not stop.is_set():
                for r in b.read_filter("point and equipRef", None):
                    if "id" not in r or "equipRef" not in r:
                        errors.append("partial record")
                b.nav(None)
        except Exception as exc:  # noqa: BLE001
            errors.append(repr(exc))

    writers = [threading.Thread(target=writer, args=(k,)) for k in range(4)]
    readers = [threading.Thread(target=reader) for _ in range(4)]
    for t in readers + writers:
        t.start()
    for t in writers:
        t.join()
    stop.set()
    for t in readers:
        t.join()
    assert errors == []
    got = {ha.ref_to_uri(r["id"].id): dict(r) for r in b.read_filter("id", None)}
    assert got == _fresh_build(app)
