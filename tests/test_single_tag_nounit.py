"""A person can say a point has no unit (Dec 23, sites a and d: controllers report 'no-units'). A tags op removing
`unit` used to preview, apply and change nothing: the record had no `unit` tag, and the Haystack read filled it
from the unit stored with the history samples (haystack_api: `unit = rec.get("unit") or unit`). Now it reads with
no unit everywhere - the record, the Haystack read (and curVal), hisRead and the tagging snapshot -
the unit it had kept as srcUnit; undo and setting a unit again bring it back.
(From /mnt/data/single-node/tagcount/repro_unit_remove.py.)"""
from __future__ import annotations

import threading
import time

import pytest
from rdflib import RDF, Literal, URIRef

from baler import ingest, record_edit
from baler.single import history, tagbase, tagchanges
from baler.store import TD

oh = pytest.importorskip("openhay")
requests = pytest.importorskip("requests")

WHO = "x@example.invalid"
SITE = "urn:site:t/main"
PT = "urn:point:sql/t/main/dev1/bi1"


@pytest.fixture
def app(tmp_path):
    from baler.single.app import App

    a = App(tmp_path / "d", graph_in_memory=True)
    a.tag_engine = None
    record_edit.create_record(a.store, "site", SITE, {"dis": "Main", "tags": {"tz": "New_York"}})
    n = URIRef(PT)
    tr = [(n, RDF.type, TD.RawPoint), (n, TD.sourceTopic, Literal("sql/t/main/dev1/bi1"))]
    for k, v in (("navName", "Fan Status"), ("srcPath", "//main/dev1/bi1"), ("srcSite", "Main")):
        tr += [(n, p, o) for p, o in ingest._tag_triples(k, v)]
    a.store.add_many(tr)
    now = int(time.time() * 1000)
    with a.pool.connection() as conn:  # a unit stored with the samples, as a load does (a known unit, so zinc keeps it)
        history.write_point_values(conn, [(PT, float(i % 2), now - (3 - i) * 60_000, "°F", "Fan Status")
                                          for i in range(3)])
    yield a
    a.close()


def _everywhere(app, base, s):
    """The point's unit as each reader sees it."""
    ref = "@" + str(next(iter(app.backend.read_filter("point", None)))["id"].id)
    snap = tagbase.snapshot(app, None, with_stats=False)
    rec = next(iter(app.backend.read_filter("point", None)))
    g = oh.decode_grid(s.get(base + "/api/read", params={"id": ref}, headers={"Accept": "text/zinc"}).text)
    hg = oh.decode_grid(s.get(base + "/api/hisRead", params={"id": ref, "range": "today"},
                              headers={"Accept": "text/zinc"}).text)
    cur = g.rows[0].get("curVal")
    return {"snapshot": next(iter(snap["points"].values()))["unit"], "record": rec.get("unit"),
            "read": g.rows[0].get("unit"), "curVal": cur.unit if isinstance(cur, oh.Number) else None,
            "hisRead": {r["val"].unit for r in hg.rows if isinstance(r.get("val"), oh.Number)} or {None}}, rec


def test_a_point_said_to_have_no_unit_reads_with_none_everywhere_and_keeps_the_original(app):
    from baler.single.app import make_server

    app.accounts.create_user("admin@example.com", "correct-horse-9", "admin")
    srv = make_server(app, "127.0.0.1", 0)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    base = f"http://127.0.0.1:{srv.server_address[1]}"
    s = requests.Session()
    s.headers["Authorization"] = "Bearer " + requests.post(base + "/auth/login", json={
        "email": "admin@example.com", "password": "correct-horse-9"}).json()["token"]
    try:
        before, _ = _everywhere(app, base, s)
        assert before == {"snapshot": "°F", "record": "°F", "read": "°F", "curVal": "°F",
                          "hisRead": {"°F"}}, before
        op = {"op": "tags", "id": PT, "set": {}, "remove": ["unit"]}
        pv = tagchanges.preview(app, [op])
        assert not pv["errors"] and pv["changes"][0]["removed"] == ["unit"]
        assert pv["changes"][0]["after"] == {"srcUnit": "°F"}
        res = tagchanges.apply(app, [op], WHO, "no unit", recompute=False)
        after, rec = _everywhere(app, base, s)
        assert after == {"snapshot": None, "record": None, "read": None, "curVal": None, "hisRead": {None}}, after
        assert rec.get("srcUnit") == "°F" and "unit" not in rec
        # undone: as it was, no srcUnit left behind
        tagchanges.undo(app, res["id"], WHO)
        again, rec = _everywhere(app, base, s)
        assert again == before and "srcUnit" not in rec
        # none again, then a unit set by hand: that unit, the mark gone
        tagchanges.apply(app, [op], WHO, "no unit", recompute=False)
        tagchanges.apply(app, [{"op": "tags", "id": PT, "set": {"unit": "%"}}], WHO, "a unit", recompute=False)
        now, rec = _everywhere(app, base, s)
        assert now["snapshot"] == now["record"] == now["read"] == "%" and rec.get("srcUnit") == "°F"
    finally:
        srv.shutdown()


def test_a_unit_written_after_it_was_cleared_wins_whoever_writes_it(app):
    """Review: clearing the unit in tagging left a mark that hid a unit set later outside tagging (the record
    editor's apply_edit, an import): curVal and hisRead stayed unitless."""
    from baler.single.app import make_server

    app.accounts.create_user("admin@example.com", "correct-horse-9", "admin")
    srv = make_server(app, "127.0.0.1", 0)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    base = f"http://127.0.0.1:{srv.server_address[1]}"
    s = requests.Session()
    s.headers["Authorization"] = "Bearer " + requests.post(base + "/auth/login", json={
        "email": "admin@example.com", "password": "correct-horse-9"}).json()["token"]
    try:
        tagchanges.apply(app, [{"op": "tags", "id": PT, "set": {}, "remove": ["unit"]}], WHO, "no unit", recompute=False)
        assert _everywhere(app, base, s)[0]["curVal"] is None
        record_edit.apply_edit(app.store, PT, {"set": {"unit": "%"}})
        now, _rec = _everywhere(app, base, s)
        assert now == {"snapshot": "%", "record": "%", "read": "%", "curVal": "%", "hisRead": {"%"}}, now
    finally:
        srv.shutdown()
