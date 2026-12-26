"""SPARQL text is built one way: values go through baler.sparql_terms (iri, iris,
lit, term, local). A crafted id, name or tag value - a `~3E` in an API ref, a
quote in a BACnet name, a newline in an imported tag - must either round-trip
or be refused; it must never reach past its own record."""

from __future__ import annotations

import ast
import pathlib
import random
import re

import pyoxigraph as ox
import pytest
from rdflib import BNode, Literal, URIRef

from baler import sparql_terms as sq

SRC = pathlib.Path(__file__).resolve().parents[1] / "src" / "baler"

# --- the helper itself ------------------------------------------------------

_NASTY = ['"', "\\", "\n", "\r", ">", "<", "#", "'", "}", "{", " ", "\t", ";", ".", "a", "é", "\x01"]


def _rand(rng, n=10):
    return "".join(rng.choice(_NASTY) for _ in range(rng.randint(0, n)))


def test_lit_round_trips_any_string():
    rng = random.Random(1234)
    store = ox.Store()
    for i in range(3000):
        s = _rand(rng)
        store.update(f"INSERT DATA {{ <urn:s:{i}> <urn:p> {sq.lit(s)} }}")
        got = [q.object.value for q in store.quads_for_pattern(ox.NamedNode(f"urn:s:{i}"), None, None)]
        assert got == [s], repr(s)
    assert len(store) == 3000


def test_iri_refuses_whatever_could_end_it_early():
    rng = random.Random(99)
    store = ox.Store()
    store.update("INSERT DATA { <urn:keep> <urn:p> <urn:o> }")
    for _ in range(3000):
        u = "urn:point:" + _rand(rng)
        try:
            text = sq.iri(u)
        except sq.SparqlTermError:
            assert not sq.is_iri(u)
            continue
        store.update(f"DELETE WHERE {{ {text} ?p ?o }}")
        store.update(f"INSERT DATA {{ {text} <urn:p> {sq.lit(u)} }}")
        got = [q.object.value for q in store.quads_for_pattern(ox.NamedNode(u), None, None)]
        assert got == [u]
    assert ox.Quad(ox.NamedNode("urn:keep"), ox.NamedNode("urn:p"), ox.NamedNode("urn:o")) in store


def test_term_escapes_rdflib_terms_or_refuses_them():
    assert sq.term(Literal('a\n\\"')) == '"a\\n\\\\\\""'
    assert sq.term(Literal(5)) == '"5"^^<http://www.w3.org/2001/XMLSchema#integer>'
    assert sq.term(Literal("x", lang="en")) == '"x"@en'
    assert sq.term("plain") == '"plain"'
    for bad in (URIRef("urn:a> <b> <c"), Literal("x", datatype=URIRef("urn:d> . <e")), BNode("a b . <x>")):
        with pytest.raises(sq.SparqlTermError):
            sq.term(bad)


def test_lit_numbers_and_booleans():
    assert sq.lit(True) == "true"
    assert sq.lit(3) == "3"
    assert sq.lit(2.5) == "2.5"
    assert sq.lit(float("inf")) == '"INF"^^<http://www.w3.org/2001/XMLSchema#double>'


# --- the source scan ------------------------------------------------------------

# SPARQL text, as opposed to SQL or HTML: a variable, a group after a keyword,
# a PREFIX declaration or a graph operation.
_SPARQLISH = re.compile(
    r"(?:^|[\s({,])\?[A-Za-z_]\w*|\b(?:WHERE|DATA|VALUES|OPTIONAL|UNION|EXISTS|MINUS)\s*\{|\bPREFIX\s+\w*:|\bGRAPH\s*<|\ba brick:"
)
# Module constants of our own namespaces and prefixes: fixed text, nothing from outside.
_CONSTANTS = {
    "PREFIXES", "_PREFIXES", "BRICK_PREFIX", "HAYSTACK_NS", "HAYSTACK", "BRICK", "BRICK_NS", "_BRICK_NS",
    "TD", "SITE_MEMBER", "_SITE_MEMBER", "HUNIT", "HTZ", "RDF", "RDFS", "OWL", "PROV", "XSD", "DICT_NS",
    "OLD_ONTOLOGY_GRAPH", "NEW_ONTOLOGY_GRAPH", "ONTOLOGY_GRAPH", "_SCHEMA_VALUES", "OLD", "NEW",
    "COMPUTED_PREFIX", "LIMIT",
}
# Calls that return a SPARQL fragment built only through sparql_terms:
# Scope.sparql (scope.py) and orphans._scope_filter, which wraps it; and
# hisquery._Compiler._var, a fresh variable name.
_FRAGMENTS = {"sparql", "_scope_filter", "_var"}
_HELPERS = {"iri", "iris", "lit", "term", "local", "triples", "fragment", "rows", "terms", "rendered", "data"}

# (file, function): SPARQL composed from fragments that function or its callers
# built through sparql_terms, or from its own variable names. Each with why.
ALLOWED = {
    ("hisquery.py", "_Compiler.*"): "the Haystack filter compiler joins fragments it built itself: variable names "
    "from _var(), operators from _SPARQL_OPS, tag names through sq.local, every value through sq.lit / sq.iri",
    ("hisquery.py", "compile_filter"): "wraps the compiler's fragments and Scope.sparql's expression",
    ("scope.py", "Scope.sparql"): "joins its own fixed tests; each prefix goes in through sq.lit",
    ("migrate.py", ""): "the one-off urn:timberdoodle: -> urn:baler: rewrite: fixed namespaces and variable names",
    ("mailer.py", "build"): "an email Content-ID header, <cid> (RFC 2392): no SPARQL in mailer",
    ("single/findings_handoff.py", "send"): "the event note 'to Name <email>', an address: no SPARQL in the hand-off",
    ("single/findings_pdf.py", "Doc.text_op"): "a PDF text operator; <hex> is a PDF hex string: no SPARQL in the PDF",
}


def _dotted(node):
    parts = []
    while isinstance(node, ast.Attribute):
        parts.append(node.attr)
        node = node.value
    if isinstance(node, ast.Name):
        parts.append(node.id)
        return list(reversed(parts))
    return None


def _text(node) -> str:
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        return node.value
    if isinstance(node, ast.JoinedStr):
        return "".join(v.value for v in node.values if isinstance(v, ast.Constant))
    return ""


def _pasted_iri(node: ast.JoinedStr) -> bool:
    vals = node.values
    for i, v in enumerate(vals):
        if isinstance(v, ast.FormattedValue):
            before = vals[i - 1].value if i and isinstance(vals[i - 1], ast.Constant) else ""
            after = vals[i + 1].value if i + 1 < len(vals) and isinstance(vals[i + 1], ast.Constant) else ""
            if str(before).endswith("<") and str(after).startswith(">"):
                return True
    return False


def _chain(node) -> list:
    """The operands of a + chain."""
    if isinstance(node, ast.BinOp) and isinstance(node.op, ast.Add):
        return _chain(node.left) + _chain(node.right)
    return [node]


def _items(node) -> list | None:
    """What a str.join() joins, when it can be seen."""
    if isinstance(node, (ast.List, ast.Tuple, ast.Set)):
        return list(node.elts)
    if isinstance(node, (ast.GeneratorExp, ast.ListComp, ast.SetComp)):
        return [node.elt]
    return None


class _Scan(ast.NodeVisitor):
    def __init__(self, path, tree):
        self.path, self.stack, self.found = path, [], []
        self.safe_locals: set[str] = set()
        self.sparql_locals: set[str] = set()
        # module-level SPARQL templates, and the modules this file imports (for `mod.CONSTANT`)
        self.templates = {t.id for n in tree.body if isinstance(n, ast.Assign) and _SPARQLISH.search(_text(n.value))
                          for t in n.targets if isinstance(t, ast.Name)}
        self.modules = {a.asname or a.name.split(".")[0] for n in ast.walk(tree)
                        if isinstance(n, (ast.Import, ast.ImportFrom)) for a in n.names}

    def _where(self):
        return ".".join(self.stack)

    # --- what may go into SPARQL text
    def _ok(self, node) -> bool:
        if isinstance(node, ast.Constant):
            return True
        if isinstance(node, ast.Call):
            name = _dotted(node.func)
            if name and name[-1] in _FRAGMENTS:
                return True
            return bool(name) and len(name) == 2 and name[0] == "sq" and name[1] in _HELPERS
        if isinstance(node, ast.JoinedStr):
            return all(self._ok(v.value) for v in node.values if isinstance(v, ast.FormattedValue))
        if isinstance(node, ast.BinOp) and isinstance(node.op, ast.Add):
            return all(self._ok(o) for o in _chain(node))
        if isinstance(node, ast.Name):
            return node.id in _CONSTANTS or node.id in self.safe_locals
        name = _dotted(node)
        if name:  # a namespace term (BRICK.hasPoint) or another module's constant (hisquery.PREFIXES)
            return name[0] in _CONSTANTS or (len(name) == 2 and name[0] in self.modules and name[1] in _CONSTANTS)
        return False

    def _sparqlish(self, node) -> bool:
        if isinstance(node, ast.Name):
            return node.id in self.templates or node.id in self.sparql_locals
        return bool(_SPARQLISH.search(_text(node)))

    def _flag(self, node, why):
        hit = (str(self.path.relative_to(SRC)), self._where(), node.lineno, why)
        if hit not in self.found:
            self.found.append(hit)

    def _need(self, node, parts, what):
        for a in parts:
            if not (self._ok(a) or isinstance(a, ast.JoinedStr)):  # an f-string is checked on its own
                self._flag(node, f"{what} {ast.unparse(a)[:60]}")
                return

    # --- scopes
    def visit_FunctionDef(self, node):
        assigned: dict[str, bool] = {}
        sparql: set[str] = set()
        saved = self.safe_locals, self.sparql_locals
        self.safe_locals = set()
        for n in ast.walk(node):
            if isinstance(n, ast.Assign):
                for t in n.targets:
                    if isinstance(t, ast.Name):
                        assigned[t.id] = assigned.get(t.id, True) and self._ok(n.value)
                        if _SPARQLISH.search(_text(n.value)):
                            sparql.add(t.id)
            elif isinstance(n, ast.AugAssign) and isinstance(n.target, ast.Name):
                assigned[n.target.id] = False
        self.safe_locals = {k for k, ok in assigned.items() if ok}
        self.sparql_locals = sparql
        self.stack.append(node.name)
        self.generic_visit(node)
        self.stack.pop()
        self.safe_locals, self.sparql_locals = saved

    visit_AsyncFunctionDef = visit_FunctionDef

    def visit_ClassDef(self, node):
        self.stack.append(node.name)
        self.generic_visit(node)
        self.stack.pop()

    # --- the ways text gets built
    def visit_JoinedStr(self, node):
        if _SPARQLISH.search(_text(node)) or _pasted_iri(node):
            for v in node.values:
                if isinstance(v, ast.FormattedValue) and not self._ok(v.value):
                    self._flag(node, f"f-string pastes {ast.unparse(v.value)[:60]}")
                    break
        self.generic_visit(node)

    def visit_BinOp(self, node):
        if isinstance(node.op, ast.Add):
            ops = _chain(node)
            if any(self._sparqlish(o) for o in ops):
                self._need(node, ops, "+ joins")
        elif isinstance(node.op, ast.Mod) and self._sparqlish(node.left):
            right = node.right.elts if isinstance(node.right, ast.Tuple) else [node.right]
            self._need(node, right, "% fills in")
        self.generic_visit(node)

    def visit_AugAssign(self, node):
        if isinstance(node.op, ast.Add) and (self._sparqlish(node.value) or (
                isinstance(node.target, ast.Name) and node.target.id in self.sparql_locals)):
            self._need(node, [node.value], "+= adds")
        self.generic_visit(node)

    def visit_Call(self, node):
        f = node.func
        if isinstance(f, ast.Attribute):
            args = [*node.args, *(k.value for k in node.keywords)]
            if f.attr == "format" and self._sparqlish(f.value):
                self._need(node, args, ".format() fills in")
            elif f.attr == "replace" and self._sparqlish(f.value):
                self._need(node, args, ".replace() puts in")
            elif f.attr == "join" and node.args:
                items = _items(node.args[0])
                if items is not None and (self._sparqlish(f.value) or any(self._sparqlish(i) for i in items)):
                    self._need(node, items, ".join() joins")
        self.generic_visit(node)


def _allowed(file, where):
    for f, fn in ALLOWED:
        if f == file and (where == fn or (fn.endswith(".*") and where.startswith(fn[:-1]))):
            return True
    return False


def scan_source(path, text):
    tree = ast.parse(text, str(path))
    s = _Scan(path, tree)
    s.visit(tree)
    return s.found


def scan():
    found = []
    for path in sorted(SRC.rglob("*.py")):
        if path.name == "sparql_terms.py":
            continue
        found += [f for f in scan_source(path, path.read_text()) if not _allowed(f[0], f[1])]
    return found


def test_sparql_is_built_only_through_sparql_terms():
    found = scan()
    assert not found, "SPARQL built by hand (use baler.sparql_terms):\n" + "\n".join(
        f"  {f}:{line} in {where}: {why}" for f, where, line, why in found)


def test_every_allowlist_entry_says_why():
    assert all(why.strip() for why in ALLOWED.values())


def test_fragment_keeps_a_class_or_path_inside_its_pattern():
    for ok in ("brick:Meter", "brick:hasPart", "(brick:feeds|brick:hasPart)", "^brick:isPartOf",
               "<https://brickschema.org/schema/Brick#hasPart>"):
        assert sq.fragment(ok) == ok
    for bad in ("brick:hasPart } ; DROP ALL ; {", 'brick:x "y"', "brick:x # rest", "brick:x\n?s ?p ?o", "",
                "brick:Meter . ?a ?b ?c . ?d ?e ?f", "brick:hasPart ; brick:feeds ?x", "brick:a, brick:b", "?p",
                "brick:Meter FILTER(true)", "<urn:a> . <urn:b>"):
        with pytest.raises(sq.SparqlTermError):
            sq.fragment(bad)


def test_local_takes_a_brick_class_name_only():
    assert sq.local("Air_Handling_Unit") == "Air_Handling_Unit"
    for bad in ("Point } UNION { ?point ?p ?o", "a:b", "", "x y"):
        with pytest.raises(sq.SparqlTermError):
            sq.local(bad)


_PROBES = {
    "f-string": 'def f(store, uri):\n    store.query(f"SELECT ?p WHERE {{ <{uri}> ?p ?o }}")\n',
    "+": 'def f(store, name):\n    store.update("DELETE WHERE { ?s <urn:p> " + name + " }")\n',
    "+ chain, keyword elsewhere": 'def f(store, a, b):\n    store.query(a + b + " WHERE { ?s ?p ?o }")\n',
    "+=": 'def f(store, uri):\n    q = "SELECT ?s WHERE { "\n    q += uri\n    store.query(q)\n',
    "module template .format": 'Q = "SELECT ?s WHERE {{ VALUES ?s {{ {v} }} }}"\ndef f(s, us):\n    s.query(Q.format(v=" ".join(us)))\n',
    "local template .format": 'def f(s, u):\n    q = "SELECT ?s WHERE {{ {v} ?p ?o }}"\n    s.query(q.format(v=u))\n',
    "%": 'def f(s, u):\n    q = "SELECT ?s WHERE { %s ?p ?o }"\n    s.query(q % u)\n',
    ".replace": 'def f(s, u):\n    s.query("SELECT ?s WHERE { X ?p ?o }".replace("X", u))\n',
    ".join of pieces": 'def f(s, u):\n    s.query(" ".join(["SELECT ?s WHERE {", u, "?p ?o }"]))\n',
    "a constant's name on another object": 'def f(s, row):\n    s.query(f"SELECT ?s WHERE {{ <{row.NEW}> ?p ?o }}")\n',
}


@pytest.mark.parametrize("probe", sorted(_PROBES))
def test_the_scan_flags_each_way_of_pasting(probe):
    assert scan_source(SRC / "probe.py", _PROBES[probe]), probe


def test_the_scan_passes_the_helpers():
    ok = ('from baler import hisquery\n'
          'def f(s, uri, us):\n'
          '    values = sq.iris(us)\n'
          '    s.query(hisquery.PREFIXES + f"SELECT ?p WHERE {{ VALUES ?x {{ {values} }} {sq.iri(uri)} ?p {sq.lit(uri)} }}")\n'
          '    s.update(f"DELETE WHERE {{ {sq.iri(uri)} {sq.iri(BRICK.hasPoint)} ?o }}")\n')
    assert scan_source(SRC / "probe.py", ok) == []


_IRI_CHARS = ["a", "b", "1", "%", "2", "F", "z", "#", "[", "]", ":", "/", "@", "?", ".", "\ue000", "\ufdd0", "é", "\x85"]


def test_without_pyoxigraph_is_iri_accepts_nothing_oxigraph_refuses(monkeypatch):
    """The scale image has no pyoxigraph: the fallback took any IRIREF, so
    `%zz`, `[1]` or a second `#` reached Oxigraph and failed the whole update."""
    rng = random.Random(7)
    cases = ["urn:a%zz", "urn:a[1]", "urn:a#b#c", "urn:\ue000", "http://h/[x]"]
    cases += ["urn:" + "".join(rng.choice(_IRI_CHARS) for _ in range(rng.randint(0, 8))) for _ in range(5000)]
    cases += ["http://" + "".join(rng.choice(_IRI_CHARS) for _ in range(rng.randint(0, 8))) for _ in range(2000)]
    verdict = {}
    for c in cases:
        try:
            ox.NamedNode(c)
            verdict[c] = True
        except ValueError:
            verdict[c] = False
    monkeypatch.setattr(sq, "_NamedNode", None)
    too_loose = [c for c in cases if sq.is_iri(c) and not verdict[c]]
    assert not too_loose, too_loose[:10]
    for good in ("urn:point:fbf/ahu-1/sat", "urn:a#b", "urn:point:a%20b", "http://[::1]:80/x", "urn:é"):
        assert sq.is_iri(good), good


def test_rendered_takes_only_one_term_as_written():
    """Saved SPARQL text (tagchanges' undo steps) is checked again before it is written back."""
    rng = random.Random(5)
    for _ in range(2000):
        s = _rand(rng)
        assert sq.rendered(sq.lit(s)) == sq.lit(s)
        assert sq.rendered(sq.lit(s, datatype="urn:baler:haystack#Ref")) == sq.lit(s, datatype="urn:baler:haystack#Ref")
    assert sq.rendered('"a\\u0001\\b"') == '"a\\u0001\\b"'  # as json.dumps wrote them before
    assert sq.rendered("<urn:point:a>") == "<urn:point:a>"
    for bad in ('"a" . <urn:x> <urn:y> "b"', "<urn:a> <urn:b>", '"a"^^<urn:a> <b>', '"a', "<urn:a b>", "?s", '"a"@en }'):
        with pytest.raises(sq.SparqlTermError):
            sq.rendered(bad)
    assert sq.data([("<urn:a>", "<urn:p>", '"x"')]) == '<urn:a> <urn:p> "x" .'


def test_scheme_end_is_the_old_pattern_in_one_pass():
    """Code scanning #73 #74: the scheme check is a scan to the first `:`,
    the same answer as `[A-Za-z][A-Za-z0-9+.-]*:` matched at the start, and
    a million-character name with no `:` costs one pass."""
    import time

    pattern = re.compile(r"[A-Za-z][A-Za-z0-9+.-]*:")
    rng = random.Random(7)
    for _ in range(50_000):
        s = "".join(rng.choice("aZ09+.-:/@ é") for _ in range(rng.randint(0, 8)))
        m = pattern.match(s)
        assert sq.scheme_end(s) == (m.end() if m else 0), s
    t0 = time.perf_counter()
    assert sq.scheme_end("A" * 1_000_000) == 0 and sq.scheme_end("A" * 1_000_000 + ":") == 1_000_001
    assert time.perf_counter() - t0 < 1.0
