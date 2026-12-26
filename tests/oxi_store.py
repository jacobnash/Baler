"""The graph store tests run on: the product's own pyoxigraph LocalStore by default.

QA C5 slipped through because the Haystack API's unit tests ran on the rdflib Store,
which takes a relative IRI (`<nope>`) that Oxigraph refuses. `make_store()` gives the
store single-node ships; `BALER_TEST_STORE=rdflib` gives the old one, for comparing.

Tests written against rdflib reach into `store.graph` to add, remove and check triples;
`OxiStore.graph` offers that much of rdflib's Graph over the Oxigraph store, so those
tests run unchanged against what production uses.
"""

from __future__ import annotations

import os

import pyoxigraph as ox
from rdflib import BNode, Graph, Literal, URIRef
from rdflib.namespace import XSD

from baler.single.graph import LocalStore
from baler.store import Store

_XSD_STRING = str(XSD.string)


def _ox(term):
    if term is None:
        return None
    if isinstance(term, URIRef):
        return ox.NamedNode(str(term))
    if isinstance(term, BNode):
        return ox.BlankNode(str(term))
    if isinstance(term, Literal):
        if term.language:
            return ox.Literal(str(term), language=term.language)
        return ox.Literal(str(term), datatype=ox.NamedNode(str(term.datatype))) if term.datatype else ox.Literal(str(term))
    raise TypeError(f"not an RDF term: {term!r}")


def _rdf(term):
    if isinstance(term, ox.NamedNode):
        return URIRef(term.value)
    if isinstance(term, ox.BlankNode):
        return BNode(term.value)
    if term.language:
        return Literal(term.value, lang=term.language)
    dt = term.datatype.value
    return Literal(term.value) if dt == _XSD_STRING else Literal(term.value, datatype=URIRef(dt))


class _Graph:
    """rdflib Graph's add/remove/contains/triples/objects/subjects/value/len over Oxigraph."""

    def __init__(self, store: ox.Store):
        self._s = store

    def _quads(self, pattern):
        s, p, o = (_ox(t) for t in pattern)
        return self._s.quads_for_pattern(s, p, o, None)

    def add(self, triple):
        self._s.add(ox.Quad(*(_ox(t) for t in triple)))

    def remove(self, pattern):
        for q in list(self._quads(pattern)):
            self._s.remove(q)

    def triples(self, pattern):
        for q in self._quads(pattern):
            yield _rdf(q.subject), _rdf(q.predicate), _rdf(q.object)

    def __contains__(self, pattern):
        return next(iter(self._quads(pattern)), None) is not None

    def __iter__(self):
        return self.triples((None, None, None))

    def __len__(self):
        return len(self._s)

    def objects(self, subject=None, predicate=None):
        return (o for _, _, o in self.triples((subject, predicate, None)))

    def subjects(self, predicate=None, obj=None):
        return (s for s, _, _ in self.triples((None, predicate, obj)))

    def value(self, subject=None, predicate=None, obj=None):
        for s, _, o in self.triples((subject, predicate, obj)):
            return o if obj is None else s
        return None

    def serialize(self, format="nt", **kw):
        g = Graph()
        for t in self:
            g.add(t)
        return g.serialize(format=format, **kw)


class OxiStore(LocalStore):
    @property
    def graph(self) -> _Graph:
        return _Graph(self.store)


def make_store():
    return Store() if os.environ.get("BALER_TEST_STORE") == "rdflib" else OxiStore()
