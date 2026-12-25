"""The sparql_terms fuzz set against the Oxigraph server (RemoteStore), not
only the embedded store: the server parses SPARQL text the same way, but the
text goes over HTTP and RemoteStore's own query/update paths. Runs when
OXIGRAPH_URL is set; everything it writes is under its own run's prefix and
removed afterwards."""

from __future__ import annotations

import os
import random
import uuid

import pytest

from baler import sparql_terms as sq

pytestmark = [pytest.mark.integration,
              pytest.mark.skipif(not os.environ.get("OXIGRAPH_URL"), reason="needs OXIGRAPH_URL (an Oxigraph server)")]

_NASTY = ['"', "\\", "\n", "\r", ">", "<", "#", "'", "}", "{", " ", "\t", ";", ".", "a", "é", "\x01", "%", "[", "~3E"]


def _rand(rng, n=10):
    return "".join(rng.choice(_NASTY) for _ in range(rng.randint(0, n)))


@pytest.fixture(params=["pyoxigraph", "without pyoxigraph"])
def remote(request, monkeypatch):
    """Both ways is_iri can check an IRI: with pyoxigraph, and with the RFC 3987
    fallback the scale image (no pyoxigraph) uses."""
    from baler.remote_store import RemoteStore

    if request.param == "without pyoxigraph":
        monkeypatch.setattr(sq, "_NamedNode", None)

    store = RemoteStore()
    key = f"sparqlfuzz-{uuid.uuid4().hex}"
    run = f"urn:point:{key}/"
    mine = f"(CONTAINS(STR(?s), {sq.lit(key)}) || CONTAINS(STR(?o), {sq.lit(key)}))"

    def outside() -> int:
        rows = list(store.query(f"SELECT (COUNT(*) AS ?n) WHERE {{ ?s ?p ?o . FILTER(!{mine}) }}"))
        return int(str(rows[0].n))
    before = outside()
    yield store, run, outside, before
    store.update(f"DELETE {{ ?s ?p ?o }} WHERE {{ ?s ?p ?o . FILTER({mine}) }}")
    assert outside() == before


def test_values_round_trip_or_are_refused_on_the_server(remote):
    from rdflib import Literal, URIRef

    from baler import record_edit

    store, run, outside, before = remote
    rng = random.Random(20261223)
    target = run + "target"
    store.add_many([(URIRef(target), URIRef("urn:baler:haystack#dis"), Literal("start"))])
    refused = landed = 0
    for i in range(1500):
        # a literal, through RemoteStore.add_many (sq.triples)
        s = _rand(rng)
        subj = URIRef(f"{run}lit/{i}")
        store.add_many([(subj, URIRef("urn:p"), Literal(s))])
        got = [str(r.o) for r in store.query(f"SELECT ?o WHERE {{ {sq.iri(subj)} {sq.iri('urn:p')} ?o }}")]
        assert got == [s], repr(s)
        # an id: refused, or a record of its own
        uri = run + "id/" + _rand(rng, 6)
        try:
            store.update(f"INSERT DATA {{ {sq.iri(uri)} {sq.iri('urn:p')} {sq.lit(uri)} }}")
            landed += 1
        except sq.SparqlTermError:
            refused += 1
        # a name, through the record editor (one update)
        dis = ("n" + str(i) + _rand(rng, 6)).strip()
        if i % 10 == 0:
            dis += "\n\\\""
        try:
            record_edit.apply_edit(store, target, {"dis": dis})
        except sq.SparqlTermError:
            continue
        got = [str(r.v) for r in store.query(f"SELECT ?v WHERE {{ {sq.iri(target)} {sq.iri('urn:baler:haystack#dis')} ?v }}")]
        assert got == [dis], repr(dis)
    assert outside() == before
    assert refused and landed


def test_a_crafted_topic_is_one_bad_message_on_the_server(remote):
    import json

    from baler import tag_ingest

    store, run, outside, before = remote
    key = run.split(":")[2].rstrip("/")
    prefix = ("x> <urn:y>) } ?s ?p ?o } ; DELETE WHERE { ?s ?p ?o } ; "
              "DELETE { ?s ?p ?o } WHERE { VALUES (?s ?p) { (<urn:z")
    msgs = [(key + prefix + "/equip/tags", json.dumps({"tags": {"bacnetSerialNumber": "S1"}}), 0.0),
            (key + "/a%zz/tags", json.dumps({"dis": "bad"}), 0.0),
            (key + "/odd/tags", json.dumps({"dis": "a\n\\\""}), 0.0),
            (key + "/ahu-1/equip/tags", json.dumps({"tags": {"bacnetSerialNumber": "S2"}, "points": ["sat"]}), 0.0)]
    out = tag_ingest.apply(store, msgs, log=lambda *_: None)
    assert out["bad"] == 2
    got = [str(r.o) for r in store.query(f"SELECT ?o WHERE {{ {sq.iri(run + 'odd')} {sq.iri('urn:baler:haystack#dis')} ?o }}")]
    assert got == ["a\n\\\""]
    assert outside() == before
