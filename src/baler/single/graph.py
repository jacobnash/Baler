"""
The entity graph for single-node Baler: an Oxigraph store embedded in the
process (pyoxigraph, the same engine the scale profile runs as a server),
with RemoteStore's interface, so hisquery's SPARQL filter compiler,
haystack_import and haystack_api run against it unchanged.

Queries see the default graph as the union of all graphs, as the compose
stack's Oxigraph does (`--union-default-graph`).
"""

from __future__ import annotations

import re
import threading
from collections import deque

import pyoxigraph as ox

from baler import sparql_terms as sq
from baler.remote_store import SparqlRow

ONTOLOGY_GRAPH = "urn:baler:ontology"
_XSD_STRING = "http://www.w3.org/2001/XMLSchema#string"
# The entities a write names: every write Baler makes binds its subjects to IRIs it spells out
# (record_edit, tag_ingest, import, delete_record); a variable in one only reaches records that
# hold a Ref to a named entity, which records.RecordIndex re-builds too.
# [^<>\s]: no IRI holds a `<`, and a run of `<urn:site:` that never closes is then read once, not once per `<`
_ENTITY_IRI = re.compile(r"<(urn:(?:point|equip|site):[^<>\s]*)>")
_CHANGES_KEPT = 4096


def _binding(term) -> dict:
    """A pyoxigraph term as a SPARQL JSON results binding (what
    RemoteStore.select returns)."""
    if isinstance(term, ox.NamedNode):
        return {"type": "uri", "value": term.value}
    if isinstance(term, ox.BlankNode):
        return {"type": "bnode", "value": term.value}
    if isinstance(term, ox.Literal):
        out = {"type": "literal", "value": term.value}
        if term.language:
            out["xml:lang"] = term.language
        elif term.datatype.value != _XSD_STRING:
            out["datatype"] = term.datatype.value
        return out
    return {"type": "literal", "value": str(term)}


def _tsv(term) -> str:
    """A term as SPARQL TSV writes it (N-Triples syntax, "" if unbound).
    Plain strings come without a datatype, as Oxigraph's server writes them."""
    if term is None:
        return ""
    if isinstance(term, ox.Literal) and not term.language and term.datatype.value == _XSD_STRING:
        return str(ox.Literal(term.value))
    return str(term)


class LocalStore:
    """RemoteStore, in-process. `path=None` keeps the graph in memory (tests)."""

    ONTOLOGY_GRAPH = ONTOLOGY_GRAPH

    def __init__(self, path: str | None = None):
        self.store = ox.Store(path) if path else ox.Store()
        self._write = threading.Lock()
        self.generation = 0  # bumped on every write
        # (generation, entity URIs the write named, or None for "can't tell": rebuild everything);
        # records.RecordIndex re-indexes just those, plus whatever refers to them
        self.changes: deque = deque(maxlen=_CHANGES_KEPT)
        self._log = threading.Lock()  # copying a deque while another thread appends raises
        # the App's write_guard.Guard: who is writing, and the rules it holds them to (None: a bare store)
        self.guard = None

    def changes_snapshot(self) -> list:
        with self._log:
            return list(self.changes)

    def _logged(self, named) -> None:
        with self._log:
            self.generation += 1
            self.changes.append((self.generation, named))

    # --- writes
    def update(self, sparql: str) -> None:
        named = frozenset(_ENTITY_IRI.findall(sparql)) or None
        with self._write:
            if self.guard is None:
                self.store.update(sparql)
            else:
                try:  # every record write passes here: the guard makes it, or refuses it with nothing written
                    self.guard.write(self, sparql, named)
                finally:
                    self._logged(named)
                return
            self._logged(named)

    _update = update

    def load_ontology(self, path: str, fmt: str = "turtle") -> None:
        mime = {"turtle": "text/turtle", "xml": "application/rdf+xml", "n3": "text/n3"}.get(fmt, "text/turtle")
        graph = ox.NamedNode(ONTOLOGY_GRAPH)
        with self._write:
            self.store.remove_graph(graph) if self.store.contains_named_graph(graph) else None
            self.store.load(path=path, format=ox.RdfFormat.from_media_type(mime), to_graph=graph)
            self._logged(None)

    def add_entity(self, uri, rdf_type) -> None:
        self.update(f"INSERT DATA {{ {sq.term(uri)} a {sq.term(rdf_type)} . }}")

    def add_relationship(self, subj, predicate, obj) -> None:
        self.update(f"INSERT DATA {{ {sq.term(subj)} {sq.term(predicate)} {sq.term(obj)} . }}")

    def remove_relationship(self, subj, predicate, obj) -> None:
        self.update(f"DELETE DATA {{ {sq.term(subj)} {sq.term(predicate)} {sq.term(obj)} . }}")

    def add_many(self, triples) -> None:
        triples = list(triples)
        if triples:
            self.update(f"INSERT DATA {{ {sq.triples(triples)} }}")

    def add_derived_from(self, computed_point, source_point) -> None:
        from baler.store import PROV

        self.add_relationship(computed_point, PROV.wasDerivedFrom, source_point)

    # --- reads
    def _solutions(self, sparql: str):
        return self.store.query(sparql, use_default_graph_as_union=True)

    def query(self, sparql: str):
        res = self._solutions(sparql)
        if isinstance(res, bool):  # ASK
            return res
        if not isinstance(res, ox.QuerySolutions):
            return list(res)
        names = [v.value for v in res.variables]
        return [SparqlRow({n: _binding(sol[n]) for n in names if sol[n] is not None}) for sol in res]

    def select(self, sparql: str) -> list[dict]:
        res = self._solutions(sparql)
        names = [v.value for v in res.variables]
        return [{n: _binding(sol[n]) for n in names if sol[n] is not None} for sol in res]

    def iter_tsv(self, sparql: str):
        """Rows as SPARQL TSV fields, the same text the Oxigraph server
        sends RemoteStore: Oxigraph's own serializer, then one split per
        line, instead of a Python term object per cell (milestone 6,
        `read point`)."""
        res = self._solutions(sparql)
        text = res.serialize(format=ox.QueryResultsFormat.TSV).decode("utf-8")
        for line in text.split("\n")[1:]:  # the first line names the variables
            if line:
                yield line.split("\t")

    def select_tsv(self, sparql: str) -> list[list[str]]:
        return list(self.iter_tsv(sparql))

    def __len__(self) -> int:
        return len(self.store)

    def flush(self) -> None:
        self.store.flush()
