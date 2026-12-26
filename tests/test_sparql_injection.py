"""Values from outside - an MQTT topic or payload, a rule definition, a scope
prefix, an API id, a display name, a filter string - reach SPARQL text. Each
must either round-trip or be refused; none may reach past its own record.
These go through public entry points only, so they also run against the code
before baler.sparql_terms existed (and fail there)."""

from __future__ import annotations

import contextlib
import json
import random
import sys
import threading
from pathlib import Path

import pytest

ox = pytest.importorskip("pyoxigraph")

from baler.single.graph import LocalStore

KEEP = ("urn:point:keep", "urn:baler:haystack#dis", "keep me")


def _store():
    s = LocalStore()
    s.update(f'INSERT DATA {{ <{KEEP[0]}> <{KEEP[1]}> "{KEEP[2]}" }}')
    return s


def _kept(store) -> bool:
    return ox.Quad(ox.NamedNode(KEEP[0]), ox.NamedNode(KEEP[1]), ox.Literal(KEEP[2])) in store.store


# --- MQTT (device): tag_ingest.apply -----------------------------------------------

def test_a_crafted_equip_topic_cannot_rewrite_the_graph():
    """An equip's inventory tags are replaced with a DELETE keyed by its uri,
    which is the topic. A topic with '>' in it ended the IRI early."""
    from baler import tag_ingest

    store = _store()
    prefix = ("x> <urn:y>) } ?s ?p ?o } ; DELETE WHERE { ?s ?p ?o } ; "
              "DELETE { ?s ?p ?o } WHERE { VALUES (?s ?p) { (<urn:z")
    msgs = [(prefix + "/equip/tags", json.dumps({"tags": {"bacnetSerialNumber": "S1"}}), 0.0),
            ("fbf/ahu-1/equip/tags", json.dumps({"tags": {"bacnetSerialNumber": "S2"}, "points": ["sat"]}), 0.0)]
    out = None
    with contextlib.suppress(Exception):  # the old code failed the batch too; what matters is the graph
        out = tag_ingest.apply(store, msgs, log=lambda *_: None)
    assert _kept(store), "the crafted topic deleted other records' triples"
    assert out is not None and out["bad"] == 1
    serial = ox.NamedNode("urn:baler:haystack#bacnetSerialNumber")
    assert [q.object.value for q in store.store.quads_for_pattern(ox.NamedNode("urn:equip:fbf/ahu-1"), serial, None)] == ["S2"]


@pytest.mark.parametrize("value", ['line one\nends in a quote \\"', 'a\n\\"', '"""\n', "tab\there \\ and \r"])
def test_a_tag_value_round_trips_whatever_it_holds(value):
    """rdflib wrote a multi-line value ending in a backslash and a quote as
    `\"\"\"...\\\\\"\"\"\"`: one quote too many, and the whole batch's INSERT failed."""
    from baler import tag_ingest

    store = _store()
    msgs = [("fbf/ahu-1/odd/tags", json.dumps({"dis": value}), 0.0),
            ("fbf/ahu-1/fine/tags", json.dumps({"dis": "fine"}), 0.0)]
    with contextlib.suppress(Exception):  # the old code's failure; what matters is what landed
        tag_ingest.apply(store, msgs, log=lambda *_: None)
    dis = ox.NamedNode("urn:baler:haystack#dis")
    got = {q.subject.value: q.object.value for q in store.store.quads_for_pattern(None, dis, None)}
    assert got.get("urn:point:fbf/ahu-1/fine") == "fine"
    assert got.get("urn:point:fbf/ahu-1/odd") == value
    assert _kept(store)


def test_without_pyoxigraph_a_bad_topic_is_one_bad_message(monkeypatch):
    """The scale image has no pyoxigraph, and is_iri's fallback let `%zz` through:
    Oxigraph refused the batch's INSERT and every message in it was lost."""
    from baler import sparql_terms as sq
    from baler import tag_ingest

    store = _store()
    monkeypatch.setattr(sq, "_NamedNode", None)
    msgs = [("fbf/ahu-1/a%zz/tags", json.dumps({"dis": "bad"}), 0.0),
            ("fbf/ahu-1/b[1]/tags", json.dumps({"dis": "bad"}), 0.0),
            ("fbf/ahu-1/fine/tags", json.dumps({"dis": "fine"}), 0.0)]
    out = None
    with contextlib.suppress(Exception):  # what matters is what landed
        out = tag_ingest.apply(store, msgs, log=lambda *_: None)
    dis = ox.NamedNode("urn:baler:haystack#dis")
    got = {q.subject.value: q.object.value for q in store.store.quads_for_pattern(None, dis, None)}
    assert got.get("urn:point:fbf/ahu-1/fine") == "fine"
    assert out is not None and out["bad"] == 2


# --- a hand edit (operator): written whole or not at all ---------------------------------

NOTE = "urn:baler:haystack#note"


def _note(store, uri):
    return [q.object.value for q in store.store.quads_for_pattern(ox.NamedNode(uri), ox.NamedNode(NOTE), None)]


def test_an_edit_with_a_backslash_quote_after_a_line_break_lands():
    from baler import record_edit

    store = _store()
    store.update(f'INSERT DATA {{ <urn:point:x> <{NOTE}> "old" }}')
    with contextlib.suppress(Exception):  # the old code's failure; what matters is what's left
        record_edit.apply_edit(store, "urn:point:x", {"set": {"note": "a\n\\\""}})
    assert _note(store, "urn:point:x") == ["a\n\\\""]


def _failing_inserts(store, monkeypatch):
    real = store.update

    def update(text):
        if "INSERT" in text:
            raise RuntimeError("the store refused the insert")
        return real(text)
    monkeypatch.setattr(store, "update", update)


@pytest.mark.parametrize("value", ["new", "\ud800"])
def test_an_edit_that_fails_to_write_leaves_the_record_as_it_was(value, monkeypatch):
    """apply_edit deleted the old tag, then add_many failed: the PATCH was a 500
    and the tag was gone. A failed write must leave the record as it was."""
    from baler import record_edit

    store = _store()
    store.update(f'INSERT DATA {{ <urn:point:x> <{NOTE}> "old" }}')
    _failing_inserts(store, monkeypatch)
    with pytest.raises((RuntimeError, ValueError)):
        record_edit.apply_edit(store, "urn:point:x", {"set": {"note": value}})
    assert _note(store, "urn:point:x") == ["old"]


# --- a fault rule's brick_class (rule definition) -------------------------------------

def test_a_rule_brick_class_cannot_widen_its_roster():
    from baler.fault_detector import _brick_class_roster

    store = _store()
    store.update('INSERT DATA { <urn:point:t> a <https://brickschema.org/schema/Brick#Temperature_Sensor> }')
    assert _brick_class_roster(store, "Temperature_Sensor") == {"urn:point:t"}
    assert _brick_class_roster(store, "Temperature_Sensor } UNION { ?point ?p ?o") == set()


# --- a scope prefix (admin) -------------------------------------------------------------

def test_a_scope_prefix_with_a_line_break_still_parses():
    """Scope.sparql escaped quotes and backslashes but not line breaks: a raw one
    inside "..." is a syntax error, and every scoped read failed."""
    from baler.scope import Scope

    store = _store()
    store.update('INSERT DATA { <urn:point:ab/x> <urn:p> "1" }')

    def seen(prefixes):
        expr = Scope(prefixes).sparql("s")
        return {str(r.s) for r in store.query(f"SELECT ?s WHERE {{ ?s <urn:p> ?o . FILTER({expr}) }}")}
    assert seen(("ab",)) == {"urn:point:ab/x"}
    assert seen(("a\nb", 'a"b\\')) == set()


# --- a Haystack ref in a filter or read by id (viewer) ----------------------------------

@pytest.mark.parametrize("ref", ["urn:point:a\nb", "urn:point:a\tb", "urn:point:a\x01b"])
def test_a_ref_with_a_control_character_is_refused_as_a_bad_request(ref):
    from baler import hisquery

    with pytest.raises(hisquery.HisQueryError):
        hisquery._uri(ref)


# --- the HTTP API, fuzzed ----------------------------------------------------------------

oh = pytest.importorskip("openhay")
requests = pytest.importorskip("requests")
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts" / "bench"))

_NASTY = ['>', '<', '"', "\\", "\n", "#", " ", "}", "{", "'", ";", ".", "a", "~3E", "~0A", "~22", "~5C", "?", "\t", "\x01"]


@pytest.fixture(scope="module")
def srv(tmp_path_factory):
    import dataset

    from baler.haystack_import import import_records
    from baler.single.app import App, make_server

    app = App(tmp_path_factory.mktemp("sparqlfuzz"), graph_in_memory=True)
    import_records(app.store, [oh.from_hayson(r) for r in json.loads(json.dumps(dataset.records(dataset.SMALL)))],
                   "site")
    app.accounts.create_user("admin@example.com", "correct-horse-9", "admin")
    app.accounts.create_user("viewer@example.com", "correct-horse-9", "viewer")
    s = make_server(app, "127.0.0.1", 0)
    threading.Thread(target=s.serve_forever, daemon=True).start()
    base = f"http://127.0.0.1:{s.server_address[1]}"
    sess = requests.Session()

    def login(email):
        tok = sess.post(base + "/auth/login", json={"email": email, "password": "correct-horse-9"}).json()["token"]
        return {"Authorization": f"Bearer {tok}", "Accept": "application/json"}
    yield app, base, sess, login("admin@example.com"), login("viewer@example.com")
    s.shutdown()
    app.close()


def _outside(app, target: str) -> int:
    t = ox.NamedNode(target)
    return sum(1 for q in app.store.store if q.subject != t and q.object != t)


def _grid(**row):
    return {"_kind": "grid", "meta": {"ver": "3.0"}, "cols": [{"name": k} for k in row], "rows": [row]}


def _rand(rng, n=6):
    return "".join(rng.choice(_NASTY) for _ in range(rng.randint(1, n)))


def test_fuzzed_ids_names_and_filters_round_trip_or_are_refused(srv):
    app, base, sess, admin, viewer = srv
    rng = random.Random(20261222)
    r = sess.post(base + "/api/read", headers=viewer, json=_grid(filter="point"))
    assert r.status_code == 200, r.text
    target = r.json()["rows"][0]["id"]["val"]
    from baler import haystack_api as ha

    target_uri = ha.ref_to_uri(target)
    outside = _outside(app, target_uri)
    statuses: dict[int, int] = {}
    for i in range(700):
        # an id: read it (viewer), edit it (admin); never someone else's triples
        evil = target + _rand(rng)
        r = sess.post(base + "/api/read", headers=viewer, json=_grid(id={"_kind": "ref", "val": evil}))
        statuses[r.status_code] = statuses.get(r.status_code, 0) + 1
        assert r.status_code in (200, 400), (evil, r.status_code, r.text[:300])
        r = sess.patch(base + "/records", headers=admin, json={"id": "@" + evil, "remove": ["sensor"]})
        assert r.status_code in (400, 404), (evil, r.status_code, r.text[:300])
        # a name: lands on the target exactly as sent, and a filter finds it by that name
        dis = ("n" + str(i) + _rand(rng).replace("~", "")).strip()  # dis is kept stripped
        if i % 10 == 0:
            dis += "\n\\\""  # a line break, then ends in backslash-quote: rdflib's n3() broke on it
        r = sess.patch(base + "/records", headers=admin, json={"id": target, "dis": dis})
        assert r.status_code == 200, (dis, r.text[:300])
        r = sess.post(base + "/api/read", headers=viewer,
                      json=_grid(filter="dis == " + json.dumps(dis, ensure_ascii=False)))
        assert r.status_code == 200, (dis, r.text[:300])
        rows = r.json()["rows"]
        assert [row["id"]["val"] for row in rows] == [target] and rows[0]["dis"] == dis, (dis, rows)
        # a filter string: any text parses or is a 400, never a server error
        flt = rng.choice(["dis == ", "point and ", "id == @", "siteRef->dis == ", ""]) + _rand(rng, 10)
        r = sess.post(base + "/api/read", headers=viewer, json=_grid(filter=flt))
        assert r.status_code in (200, 400), (flt, r.status_code, r.text[:300])
        if i % 50 == 49:
            assert _outside(app, target_uri) == outside, (i, evil, dis, flt)
    assert statuses.get(400, 0) + statuses.get(200, 0) == 700


def test_a_bulk_edit_that_fails_changes_no_record(srv, monkeypatch):
    app, base, sess, admin, viewer = srv
    ids = [r["id"]["val"] for r in sess.post(base + "/api/read", headers=viewer, json=_grid(filter="point")).json()["rows"][:3]]
    r = sess.post(base + "/records/bulk", headers=admin, json={"ids": ids, "set": {"note": "old"}})
    assert r.status_code == 200, r.text
    from baler import haystack_api as ha

    uris = [ha.ref_to_uri(i) for i in ids]
    _failing_inserts(app.store, monkeypatch)
    r = sess.post(base + "/records/bulk", headers=admin, json={"ids": ids, "set": {"note": "new"}})
    assert r.status_code >= 400
    monkeypatch.undo()
    assert [_note(app.store, u) for u in uris] == [["old"]] * 3



@pytest.mark.parametrize(("flt", "matches"), [
    ('dis == "\\ud83d\\ude00"', {"urn:point:smile"}),  # a surrogate pair is one character
    ("curVal > 1e400", set()),                           # infinity is a number like any other
    ("curVal < -1e400 or point", {"urn:point:smile"}),
])
def test_a_filter_value_compiles_to_a_query_that_runs(flt, matches):
    """`{val.val!r}` wrote 1e400 as `inf`, a SPARQL syntax error at query time:
    the handlers catch HisQueryError only, so that was a 500 (scale profile, or
    any read that compiles the filter to SPARQL)."""
    from baler import hisquery

    store = _store()
    store.update('INSERT DATA { <urn:point:smile> <urn:baler:haystack#dis> "\\U0001F600" ; '
                 '<urn:baler:haystack#curVal> 5.0 ; <urn:baler:haystack#hasTag> "point" }')
    q = hisquery.compile_filter(hisquery.parse_query(flt).filter)
    assert {str(r.s) for r in store.query(q)} & {"urn:point:smile", KEEP[0]} == matches


def test_half_a_surrogate_pair_in_a_filter_is_the_filters_fault():
    """`\\ud800` decoded to a lone surrogate; sq.lit refused it with an error the
    handlers don't catch (a 500). It's a HisQueryError now, as any bad filter is."""
    from baler import hisquery

    with pytest.raises(hisquery.HisQueryError):
        hisquery.compile_filter(hisquery.parse_query('dis == "\\ud800"').filter)
